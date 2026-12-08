import asyncio
import json
import re

import httpx

from recon import judge
from recon.models import Job
from recon.store import Store

PROFILE = """Jane Doe | jane.doe@northeastern.edu | (617) 555-0142 | linkedin.com/in/janedoe
https://github.com/janedoe
MS CS, Northeastern (2024 - 2026). Python, TypeScript, AWS, Postgres. Built a RAG chatbot."""

# overall = 0.5 * 80 + 0.3 * 90 + 0.2 * 75 = 82
GOOD = {"sponsorship": "unclear", "citizenship_or_clearance": False, "required_years": 2, "max_years_allowed": None,
        "is_software": True, "seniority": "junior", "skills_match": 80, "level_fit": 90, "domain_fit": 75,
        "why": "Strong Python and AWS overlap. RAG project matches.", "missing_skills": ["Go"],
        "unmet_minimums": [], "resume": "ai"}


def job(n, description="Build APIs in Python on AWS."):
    return Job(f"greenhouse:co:{n}", "Co", f"Software Engineer {n}", "NYC", "u", None, "greenhouse", 1,
               description)


def gemini(answers: list):
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(answers)}]}}]})


def asked(request) -> list[str]:
    """job_ids in a request's prompt, in order."""
    return re.findall(r"^job_id: (\S+)$", json.loads(request.content)["contents"][0]["parts"][0]["text"], re.M)


def answering(answer=lambda job_id: GOOD, sent=None):
    """Mock Gemini: answers every job in the batch with answer(job_id) (None: leave it out)."""
    def handler(request):
        if sent is not None:
            sent.append(request)
        return gemini([dict(a, job_id=i) for i in asked(request) if (a := answer(i)) is not None])
    return httpx.MockTransport(handler)


def setup(tmp_path, monkeypatch, jobs):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("CANDIDATE_PROFILE", PROFILE)
    monkeypatch.setattr(judge, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    s = Store(tmp_path / "t.db")
    for j in jobs:                    # one at a time so first_seen_at differs: newest last
        s.upsert_many([(j, "match", None, None, "new")])
        s.execute("UPDATE jobs SET first_seen_at=? WHERE job_id=?", (f"2026-11-{int(j.job_id.split(':')[-1]):02}", j.job_id))
    s.commit()
    return s


def row(s, job_id):
    return s.execute("SELECT decision, reason, fit_score, ai_why, ai_missing, ai_resume, ai_scored_at,"
                     " ai_skills, ai_level, ai_domain FROM jobs WHERE job_id=?", (job_id,)).fetchone()


def test_profile_contact_info_is_removed():
    out = judge.scrub(PROFILE)
    for secret in ["jane.doe@", "555-0142", "linkedin.com", "github.com"]:
        assert secret not in out
    assert "2024 - 2026" in out and "RAG chatbot" in out


def test_vetoes():
    assert judge.veto(GOOD) is None
    assert judge.veto(dict(GOOD, sponsorship="no")) == "ai: no sponsorship"
    assert judge.veto(dict(GOOD, citizenship_or_clearance=True)) == "ai: citizenship/clearance"
    assert judge.veto(dict(GOOD, is_software=False)) == "ai: not software"
    assert judge.veto(dict(GOOD, required_years=5)) == "ai: 5+ years"
    assert judge.veto(dict(GOOD, required_years=4)) is None
    assert judge.veto(dict(GOOD, required_years=None)) is None

    # experience caps are flagged, never vetoed: "less than 18 months" -> 1, "0-2 years" -> 2
    for cap, flag in [(0, "exp cap: max 0 yrs"), (1, "exp cap: max 1 yr"), (2, "exp cap: max 2 yrs"),
                      (3, None), (None, None)]:
        assert judge.veto(dict(GOOD, max_years_allowed=cap)) is None
        assert judge.cap_flag(dict(GOOD, max_years_allowed=cap)) == flag


def test_rubric_overall_is_the_weighted_sum_of_the_parts():
    assert judge.clean(dict(GOOD, job_id="x"))["fit_score"] == 82
    a = judge.clean(dict(GOOD, job_id="x", skills_match=140, level_fit=-5, domain_fit=100))
    assert (a["skills_match"], a["level_fit"], a["fit_score"]) == (100, 0, 70)    # clamped to 0-100 first


def test_malformed_answers_are_rejected():
    ok = dict(GOOD, job_id="x")
    assert judge.clean(ok)
    for bad in [dict(ok, skills_match="high"), dict(ok, level_fit=True), dict(ok, seniority="principal"),
                dict(ok, why="  "), {k: v for k, v in ok.items() if k != "domain_fit"}, "not an object"]:
        assert judge.clean(bad) is None


def test_scores_newest_first_in_one_batch_and_vetoes_become_skips(tmp_path, monkeypatch):
    s = setup(tmp_path, monkeypatch, [job(1), job(2), job(3, description="")])
    sent = []
    # job 2 is newer, so it goes first; job 3 has no description, so it isn't sent
    asyncio.run(judge.run(limit=10, pace=0, transport=answering(
        lambda i: GOOD if i.endswith(":2") else dict(GOOD, sponsorship="no", skills_match=60, level_fit=60,
                                                    domain_fit=60), sent)))
    assert len(sent) == 1 and asked(sent[0]) == ["greenhouse:co:2", "greenhouse:co:1"]
    r = sent[0]
    assert r.headers["x-goog-api-key"] == "test-key" and "test-key" not in str(r.url)
    assert "jane.doe" not in r.content.decode() and "555-0142" not in r.content.decode()
    config = json.loads(r.content)["generationConfig"]
    assert config["responseMimeType"] == "application/json" and config["responseSchema"]["type"] == "ARRAY"
    assert row(s, "greenhouse:co:2")[:6] == ("match", None, 82, GOOD["why"], "Go", "ai")
    assert row(s, "greenhouse:co:2")[7:] == (80, 90, 75)                # the rubric parts
    assert row(s, "greenhouse:co:1")[:3] == ("skip", "ai: no sponsorship", 60)
    assert row(s, "greenhouse:co:3")[6] is None                       # unjudged


def test_batches_of_six(tmp_path, monkeypatch, capsys):
    setup(tmp_path, monkeypatch, [job(n) for n in range(1, 15)])
    sent = []
    asyncio.run(judge.run(limit=20, pace=0, transport=answering(sent=sent)))
    assert [len(asked(r)) for r in sent] == [6, 6, 2]
    assert asked(sent[0])[0] == "greenhouse:co:14"                    # newest first
    assert "14 judged of 14 queued in 3 requests" in capsys.readouterr().out


def test_429_backs_off_once_then_stops(tmp_path, monkeypatch):
    s = setup(tmp_path, monkeypatch, [job(n) for n in range(1, 6)])
    monkeypatch.setattr(judge, "MAX_WAIT", 0)
    monkeypatch.setattr(judge, "BATCH", 2)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return gemini([dict(GOOD, job_id=i) for i in asked(request)])
        return httpx.Response(429, json={"error": {"code": 429, "details": [
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7s"}]}})

    asyncio.run(judge.run(limit=10, pace=0, transport=httpx.MockTransport(handler)))
    assert len(calls) == 3                         # jobs 5+4 ok, jobs 3+2: 429, retry 429, stop
    assert row(s, "greenhouse:co:5")[2] == 82 and row(s, "greenhouse:co:4")[2] == 82
    assert all(row(s, f"greenhouse:co:{n}")[6] is None for n in (1, 2, 3))


def test_daily_quota_stops_without_retry(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, [job(1), job(2)])
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"error": {"code": 429, "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})

    assert asyncio.run(judge.run(limit=10, pace=0, transport=httpx.MockTransport(handler))) == []
    assert len(calls) == 1


def test_bad_response_leaves_the_whole_batch_for_next_run(tmp_path, monkeypatch):
    s = setup(tmp_path, monkeypatch, [job(1), job(2)])
    asyncio.run(judge.run(limit=10, pace=0, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "not json"}]}}]}))))
    assert row(s, "greenhouse:co:1")[6] is None and row(s, "greenhouse:co:2")[6] is None


def test_one_malformed_answer_is_retried_alone_next_run(tmp_path, monkeypatch, capsys):
    s = setup(tmp_path, monkeypatch, [job(1), job(2), job(3), job(4)])
    # job 3's score is text, job 2 is missing, plus an answer for a job that wasn't asked
    # and a repeat of job 4: only jobs 4 and 1 count
    def handler(request):
        return gemini([dict(GOOD, job_id="greenhouse:co:4"), dict(GOOD, job_id="greenhouse:co:3", skills_match="high"),
                       dict(GOOD, job_id="greenhouse:co:1"), dict(GOOD, job_id="greenhouse:co:9"),
                       dict(GOOD, job_id="greenhouse:co:4", skills_match=0)])
    asyncio.run(judge.run(limit=10, pace=0, transport=httpx.MockTransport(handler)))
    out = capsys.readouterr().out
    assert "2 judged of 4 queued in 1 requests" in out and "2 failed" in out
    assert row(s, "greenhouse:co:4")[2] == 82 and row(s, "greenhouse:co:1")[2] == 82   # first answer for 4 kept
    assert row(s, "greenhouse:co:3")[6] is None and row(s, "greenhouse:co:2")[6] is None

    sent = []
    asyncio.run(judge.run(limit=10, pace=0, transport=answering(sent=sent)))
    assert [asked(r) for r in sent] == [["greenhouse:co:3", "greenhouse:co:2"]]   # only the two left over
    assert row(s, "greenhouse:co:3")[2] == 82


def test_ci_prints_counts_only(tmp_path, monkeypatch, capsys):
    setup(tmp_path, monkeypatch, [job(1)])
    monkeypatch.setenv("CI", "true")
    asyncio.run(judge.run(limit=10, pace=0, transport=answering()))
    out = capsys.readouterr().out
    assert "1 judged" in out and "Software Engineer" not in out and "Python" not in out


def test_ai_veto_survives_recheck(tmp_path, monkeypatch):
    s = setup(tmp_path, monkeypatch, [job(1)])
    s.save_scores([("greenhouse:co:1", judge.clean(dict(GOOD, job_id="greenhouse:co:1", sponsorship="no")),
                    "ai: no sponsorship")])
    s.upsert_many([(job(1), "match", None, None, "new")])            # rules still say match
    assert row(s, "greenhouse:co:1")[:2] == ("skip", "ai: no sponsorship")


def test_skipped_jobs_store_no_description(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_many([(job(1), "match", None, None, "new"), (job(2), "skip", "no sponsorship", None, "new")])
    descs = dict(s.execute("SELECT job_id, description FROM jobs").fetchall())
    assert descs == {"greenhouse:co:1": "Build APIs in Python on AWS.", "greenhouse:co:2": None}


def test_queue_new_first_then_backlog_by_tier(tmp_path):
    s = Store(tmp_path / "t.db")
    rows = [  # (n, status, tier, first_seen_at)
        (1, "backlog", 3, "2026-11-09"), (2, "backlog", 1, "2026-11-01"), (3, "backlog", 1, "2026-11-05"),
        (4, "new", 3, "2026-11-02"), (5, "new", 1, "2026-11-08"), (6, "applied", 1, "2026-11-09")]
    for n, status, tier, seen in rows:
        j = job(n)
        j.tier = tier
        s.upsert_many([(j, "match", None, None, status)])
        s.execute("UPDATE jobs SET first_seen_at=? WHERE job_id=?", (seen, j.job_id))
    assert [r["job_id"][-1] for r in s.unscored(10)] == ["5", "4", "3", "2", "1", "6"]


def test_experience_cap_is_saved_and_stays_a_match(tmp_path, monkeypatch, capsys):
    s = setup(tmp_path, monkeypatch, [job(1)])
    asyncio.run(judge.run(limit=10, pace=0, transport=answering(
        lambda i: dict(GOOD, required_years=None, max_years_allowed=1))))
    assert row(s, "greenhouse:co:1")[:2] == ("match", None)
    assert "FLAG exp cap: max 1 yr" in capsys.readouterr().out
    assert s.execute("SELECT ai_max_years FROM jobs").fetchone()[0] == 1


def test_my_rating_survives_a_recheck(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_many([(job(1), "match", None, None, "new")])
    s.execute("UPDATE jobs SET my_rating=-1, rated_at='2026-11-11T12:00:00+00:00'")
    s.upsert_many([(job(1), "match", None, None, "new")])
    assert s.execute("SELECT my_rating, rated_at FROM jobs").fetchone() == (-1, "2026-11-11T12:00:00+00:00")


def test_citizenship_must_be_stated_not_inferred():
    # real SteerBridge posting was vetoed for "federal acquisition" and "Paid Federal Holidays" alone
    rule = " ".join(judge.INSTRUCTIONS.split())
    assert "true only if the posting EXPLICITLY states" in rule
    assert "Never infer it: a government contractor, federal clients" in rule and "federal holidays" in rule


def test_an_unmet_minimum_caps_the_fit_and_leads_missing():
    # real Apple "Software Engineer, ETS (IdMS)": minimum 2+ years of Core Java/JEE; Gemini said skills 80
    from recon.judge import clean
    a = clean(dict(GOOD, job_id="apple:1", skills_match=80, level_fit=80, domain_fit=80, missing_skills=["Spring"],
                   unmet_minimums=[{"requirement": "2+ years of Core Java, JEE and multithreading", "kind": "language_or_framework"}]))
    assert a["skills_match"] == 60                       # a required language missing: skills can't be high
    assert a["fit_score"] == 60                           # any unmet minimum: capped at 60
    assert a["missing_skills"][0] == "2+ years of Core Java, JEE and multithreading"
    # real Google "Automatic Prompt Optimization": 1 year of recommendation/ranking models in production
    g = clean(dict(GOOD, job_id="google:1", skills_match=85, level_fit=75, domain_fit=95,
                   unmet_minimums=[{"requirement": "1 year building recommendation/ranking models in production", "kind": "domain"}]))
    assert g["skills_match"] == 85 and g["fit_score"] == 60   # a domain gap caps the fit, not the skills part


def test_all_minimums_met_keeps_a_good_match_good():
    # real Microsoft "Software Engineer II" (Azure Monitor): a correct high score stays high
    from recon.judge import clean
    a = clean(dict(GOOD, job_id="ms:1", skills_match=85, level_fit=75, domain_fit=85, unmet_minimums=[]))
    assert a["fit_score"] == 82


def test_bad_unmet_minimums_are_malformed():
    from recon.judge import clean
    assert clean(dict(GOOD, job_id="x", unmet_minimums=[{"requirement": "Java", "kind": "vibes"}])) is None
    assert clean(dict(GOOD, job_id="x", unmet_minimums=[{"requirement": "", "kind": "years"}])) is None


def test_the_judge_reads_minimums_first_without_boilerplate():
    from recon.judge import focus
    posting = ("About us: we are great. " * 300 + "Benefits: free lunch. Minimum qualifications: 2 years of Java. "
               "Preferred qualifications: Kafka.")
    text = focus(posting)
    assert text.startswith("MINIMUM QUALIFICATIONS: 2 years of Java.")   # not cut off behind the company pitch
    assert "PREFERRED QUALIFICATIONS: Kafka." in text and "free lunch" not in text


def test_a_rejudge_takes_former_best_bets_first(tmp_path):
    s = Store(tmp_path / "t.db")
    for n, status, fit, level in [(1, "new", None, "unknown"), (2, "backlog", 84, "ii"), (3, "backlog", 50, "entry")]:
        s.upsert_many([(job(n), "match", None, None, status)])
        s.execute("UPDATE jobs SET fit_score = ?, level = ?, status = ? WHERE job_id = ?", (fit, level, status, f"greenhouse:co:{n}"))
    s.commit()
    assert [j["job_id"] for j in s.unscored(3)] == ["greenhouse:co:2", "greenhouse:co:1", "greenhouse:co:3"]


def test_generic_years_are_met_by_your_experience_specific_ones_are_not():
    from recon.judge import clean, generic_years_met
    # real Amazon "Software Dev Engineer, AWS ECS": a generic line, met by ~3 years
    assert generic_years_met("2+ years of building complex software systems experience")
    assert generic_years_met("2+ years of non-internship professional software development experience")
    assert not generic_years_met("5+ years of software development experience")         # more than you have
    # real Amazon basic qualification: specific languages stay a gap
    assert not generic_years_met("1+ years of C#, C++, Java, or Perl experience")
    a = clean(dict(GOOD, job_id="amazon:ecs", skills_match=85, level_fit=80, domain_fit=85,
                   unmet_minimums=[{"requirement": "2+ years of building complex software systems experience", "kind": "years"}]))
    assert a["fit_score"] == 84 and a["unmet_minimums"] == []    # not capped
    b = clean(dict(GOOD, job_id="amazon:sde", skills_match=85, level_fit=80, domain_fit=85,
                   unmet_minimums=[{"requirement": "1+ years of C#, C++, Java, or Perl experience", "kind": "language_or_framework"}]))
    assert b["fit_score"] == 60 and b["skills_match"] == 60     # still capped


def test_instructions_cover_generic_years_and_or_similar():
    from recon.judge import INSTRUCTIONS
    assert "GENERIC years line" in INSTRUCTIONS and '"X or similar"' in INSTRUCTIONS
    assert "JavaScript isn't Java" in INSTRUCTIONS


def test_a_language_list_you_dont_work_in_is_always_a_gap():
    from recon.judge import clean, language_gaps, with_gaps
    # real Amazon "Software Development Engineer, Amazon Q" basic qualification
    amazon = ("BASIC QUALIFICATIONS: - 2+ years of non-internship professional software development experience - "
              "Programming experience with at least one software programming language - 1+ years of experience "
              "developing software applications, tools, systems, and services using: C#, C++, Java, or Perl experience")
    gaps = language_gaps(amazon.replace("BASIC QUALIFICATIONS:", "Minimum qualifications:"))
    assert gaps == ["1+ years with C#, C++, Java, or Perl"]
    a = with_gaps(clean(dict(GOOD, job_id="amazon:q", skills_match=85, level_fit=80, domain_fit=85)), gaps)
    assert a["fit_score"] == 60 and a["skills_match"] == 60 and "Java" in a["missing_skills"][0]
    # a list that includes one of your languages isn't a gap; preferred lists never are
    assert language_gaps("Minimum qualifications: Experience with Python, Java, or Go.") == []
    assert language_gaps("Preferred qualifications: Experience with C++, Java or Rust.") == []
    assert language_gaps("Minimum qualifications: Experience with JavaScript and TypeScript.") == []


def test_example_language_lists_are_not_gaps():
    from recon.judge import language_gaps
    # real Twitch, Stripe and Read AI lines: examples or your language first
    assert language_gaps("Minimum qualifications: Proficient coding skills in modern languages and frameworks such as "
                         "Go, React, Kotlin, Swift.") == []
    assert language_gaps("Minimum qualifications: Ability to write high-quality code (in programming languages like Go, "
                         "Java, C++).") == []
    assert language_gaps("Minimum qualifications: Proficiency in Python (or similar languages such as Java, C++).") == []
    # real Twitch Payments: a closed list
    assert language_gaps("Minimum qualifications: Proficient experience level in one or more of the following "
                         "language: Go, Ruby, Java, C++.") != []


ROBINHOOD = ("Exceptional office experience with catered meals, events, and comfortable workspaces. Position "
             "Restriction: This position is restricted to US citizens or lawful permanent residents In addition to "
             "the base pay range listed below, this role is also eligible for bonus opportunities + equity + benefits.")


def test_a_citizenship_restriction_is_a_veto_even_when_the_model_misses_it(tmp_path, monkeypatch):
    # Robinhood "Software Engineer, Web, Government Products" reached Best bets with fit 81
    s = setup(tmp_path, monkeypatch, [job(1, description=ROBINHOOD)])
    asyncio.run(judge.run(limit=10, pace=0, transport=answering()))   # the model says citizenship: false
    assert row(s, "greenhouse:co:1")[:2] == ("skip", "ai: citizenship/clearance")


def test_required_csharp_dotnet_and_big_data_stacks_are_unmet_minimums():
    from recon.judge import stack_gaps
    for line, stack in [
        ("Hands-on experience developing applications with .NET and C#.", "C#/.NET"),               # Humana
        ("Solid proficiency in C# and .NET, with experience building production services.", "C#/.NET"),   # Topstep
        ("At least 3 years of experience developing enterprise applications using Java or C#.", "C#/.NET"),  # Schwab
        ("Microsoft .NET Framework (C#) experience.", "C#/.NET"),                                     # Trane
        ("1+ years of big data technologies such as AWS, Hadoop, Spark, Pig, Hive, Lucene/SOLR or Storm/Samza "
         "experience.", "Spark/Hadoop/Scala"),                                                       # Amazon
        ("Experience with big data systems and related technologies (Spark, Flink, ClickHouse, HBase etc.);",
         "Spark/Hadoop/Scala"),                                                                      # TikTok
        ("3+ years of programming experience in Java or Scala.", "Spark/Hadoop/Scala"),               # Apple
        ("Big data processing: production Spark in PySpark and/or Scala for batch and streaming.",
         "Spark/Hadoop/Scala"),                                                                      # Modus Create
    ]:
        gaps = stack_gaps(f"Minimum qualifications: Bachelor's degree in CS. {line} Strong communication skills.")
        assert [g.split(":")[0] for g in gaps] == [stack], line


def test_stack_lines_that_are_optional_or_offer_your_language_are_not_gaps():
    from recon.judge import stack_gaps
    for line in [
        "Experience programming with at least one modern language such as Python, Ruby, Golang, Java, C++, C#, Rust.",  # Amazon
        "4+ years technical engineering experience with coding in languages including, but not limited to, C, C++, "
        "C#, Java, JavaScript, or Python OR equivalent experience.",                                 # Microsoft
        "Proficiency in at least one programming language such as Java, Golang, Python, Scala, or C++.",   # TikTok
        "Languages may include C# (.NET 10), Python, and JavaScript/TypeScript.",                     # Cross River
        "Experience with large-scale data processing systems, preferably Spark.",                      # CHEP
        "Skills in OOP language such as C# or other JVM language, such as Scala are welcome.",        # PayPay
        "Our stack includes Scala & Typescript.",                                                     # Robinhood
        "Experience with Spark is a plus.",
        "The Extras: Exposure to .NET (C#), AWS, or messaging systems.",                              # Vestwell
        "Experience contributing to Node.js and/or C# back-end services and relational database solutions.",   # Path Robotics
        "You will work across C# services and modern web front ends built with Node.js, React, and Next.js.",  # Flexi
    ]:
        assert stack_gaps(f"Minimum qualifications: {line} Strong communication skills.") == [], line
    # preferred section: never a gap
    assert stack_gaps("Minimum qualifications: Python. Preferred qualifications: C# and .NET; Spark.") == []
    # the existing language-list rule owns lists of languages (no duplicate gap)
    assert stack_gaps("Minimum qualifications: 1+ years of designing and developing distributed software applications, "
                      "tools, systems, and services using: C#, C++, Java, or Perl experience.") == []


def test_hands_on_generic_years_line_is_met_by_your_experience():
    # TikTok: "1 year of hands-on experience in software development" capped fit at 60 as unmet
    from recon.judge import generic_years_met
    assert generic_years_met("1 year of hands-on experience in software development")
    assert not generic_years_met("1 year of hands-on experience with Go")
