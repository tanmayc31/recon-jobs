from recon.filters import classify, is_match, location_status
from recon.models import Job


def job(title, location="New York, NY", description=""):
    return Job("x", "Co", title, location, "", None, "greenhouse", 1, description)


def test_keeps_entry_roles():
    assert is_match(job("Software Engineer, New Grad"))
    assert is_match(job("Software Development Engineer - Early Career 2027"))
    assert is_match(job("Full Stack Engineer"))
    assert is_match(job("Cloud Engineer I", "Remote - US"))
    assert is_match(job("Forward Deployed Engineer"))
    assert is_match(job("Software Engineer II"))
    assert is_match(job("Software Engineer 2, Backend"))
    assert is_match(job("Technology Leadership Development Program - Software Engineer"))


def test_drops_senior_students_non_eng():
    for t in ["Senior Software Engineer", "Staff Backend Engineer", "Engineering Manager, Cloud",
              "Software Engineer Intern", "Software Engineer, Internship",
              "High School Internship, Software Engineering (Summer 2027)",
              "Software Engineer 3, Atlas Clusters Platform", "Systems PhD - Software Engineer",
              "FP&A Analyst, Cloud Finance", "Deployment Strategist - Japan Forward Deployed",
              "Technical Consultant, Strategic, Oracle Cloud", "Solutions Engineer",
              "Cloud Sales Account Executive",
              "Data Center Infrastructure Electrical Engineer",
              "Mechanical Engineer, PCBA Test Infrastructure, Robotics",
              "Hardware / Software CoDesign Engineer  - 3P", "Support Engineer, AI Infrastructure",
              "Software Quality Assurance Engineer",
              "Infrastructure Network & Supply Engineer - FTC (6 months)",
              "Security Engineer, Infrastructure Security",
              "Full Stack Engineer - 4 (Java, JavaScript, TypeScript, AWS)",
              "Software Engineer – 5",
              "Vice President, AI / Machine Learning Software Engineer",
              "Engineering-Seattle, WA-Vice President, Software Engineering Higher testing",
              "Software Engineer - VP - Cloud Platform",
              "Software Engineer 6 - Feature Infrastructure", "Software Engineering 5 - Ads Conversion Attribution",
              "Software Engineer in Test 5 - Android Player",
              "Software Development Engineer in Test 5, TV & Web Player - Developer Experience & Release Quality",
              "Software Engineer, Container Infrastructure (Technical Leadership)",
              "Software Engineer Leadership, Machine Learning RecSys",
              "Cyber - Manger: Forward Deployed Engineering"]:
        assert not is_match(job(t)), t


def test_location():
    assert not is_match(job("Software Engineer", "London, UK"))
    assert not is_match(job("Software Engineer", "Remote - Bangalore, India"))
    assert not is_match(job("Software Engineer", "Remote - Brazil"))
    assert not is_match(job("Software Engineer", "Toronto, Vancouver, Canada-Remote"))
    assert is_match(job("Software Engineer", "SEA, SF, NY, Toronto"))
    assert is_match(job("Software Engineer", "US-Remote, Chicago"))
    for loc in ["Belgrade, Serbia", "Gurugram", "Sao Paulo", "Barcelona", "Taiwan",
                "Bucharest", "Zurich, Switzerland", "Abu Dhabi, UAE"]:
        assert not is_match(job("Software Engineer", loc)), loc
    for loc in ["Remote", "Hybrid", "N/A", "In-Office", ""]:
        keep, flags = classify(job("Software Engineer", loc))
        assert keep and "location?" in flags, loc
    assert is_match(job("Software Engineer, Security Rules", "Austin, TX"))


def test_vague_location_reads_description():
    # Real Cloudflare postings: location field says "Hybrid", the city is in the description
    intro = "to keep the Internet moving forward, you'll fit right in. "
    london = intro + "Available Locations: London About Engineering at Cloudflare Cloudflare's Engineering team"
    assert not is_match(job("Software Engineer, CDN Configuration Group", "Hybrid", london))
    austin = intro + "Available Locations: Austin, TX What you'll do We're building"
    keep, flags = classify(job("Software Engineer, Security Rules", "Hybrid", austin))
    assert keep and flags == []
    # "or" between cities must not read as Oregon
    eu = intro + "Available Locations: London or Lisbon About the Department Emerging Technologies"
    assert not is_match(job("Software Engineer, Agentic Commerce", "Hybrid; In-Office", eu))
    mixed = intro + ("Available Locations: Austin, TX | New York, NY | San Francisco, CA or London, UK "
                     "(Hybrid) About the team")
    assert is_match(job("Software Engineer, R2 Gateway", "In-Office", mixed))
    # No "Available Locations" line: still kept, still flagged
    assert classify(job("Software Engineer", "Hybrid; In-Office"))[1] == ["location?"]


def test_cloud_whole_word():
    assert not is_match(job("Response Engineer - Cloudflare Managed Defense Center (CMDC)"))
    assert is_match(job("Cloud Engineer I", "Remote - US"))


def test_drops_specialty_tracks():
    for t in ["Software Engineer, TPU Compilers", "Software Engineer, Accelerators",
              "Software Engineer, AI accelerator Runtime", "Software Engineer, Kernel Performance & AI Tooling",
              "Systems Software Engineer, Silicon Bringup", "Firmware Engineer, RTOS, Consumer Devices",
              "Embedded Engineer, Compliance [Office of the CTO]", "Control Systems Software Engineer, Robotics",
              "Backend Engineer, Consumer Devices", "Software Engineer, GPU Infrastructure - HPC",
              "Software Engineer, RDMA Networking"]:
        assert not is_match(job(t)), t
    assert is_match(job("Frontend Software Engineer, ChatGPT Space", "San Francisco"))


def test_gov_flag():
    keep, flags = classify(job("Forward Deployed Software Engineer - US Government", "Washington, D.C."))
    assert keep and flags == ["gov/clearance?"]


def test_drops_internships_and_coops_with_a_reason():
    # real titles: Nvidia's plural "Internships" slipped past the old rule
    for t in ["NVIDIA 2027 Internships: Software Engineering", "NVIDIA 2027 Internships: Systems Software Engineer",
              "Software Engineer Intern", "Software Engineering Interns - Summer 2027",
              "Software Engineer Co-op (Spring 2027)", "Software Developer Co-ops", "Software Engineer, Coop"]:
        assert classify(job(t)) == (False, ["intern/co-op"]), t
    assert is_match(job("Software Engineer, Internal Tools"))       # "Internal" isn't "intern"
    assert is_match(job("Backend Engineer, International Payments"))
    assert classify(job("Senior Software Engineer")) == (False, ["title: Senior"])   # the word that dropped it
    assert classify(job("Sr Backend Software Engineer I")) == (False, ["title: Sr"])


def test_leading_country_code_is_not_a_us_state():
    # real Workday locations (DXC, Iberdrola-style "ESP - MD - LAS ROZAS"): MD here is Madrid, not Maryland
    for loc in ["ESP - MD - LAS ROZAS", "ESP - MD - LAS ROZAS; ESP - AR - ZARAGOZA",
                "ITA - MI - CERNUSCO SUL NAVIGLIO", "CRI - SJ - SAN JOSE",
                "AUS - VIC - MELBOURNE; AUS - WA - PERTH; AUS - NSW - MACQUARIE PARK"]:
        assert classify(job("Forward Deployed Engineer", loc)) == (False, ["non-US location"]), loc
    # US city codes in the same spot, and a US site listed next to a foreign one
    for loc in ["USA - Daytona Beach, FL", "RTP - Durham, NC", "NYC - New York", "ESP - MD - LAS ROZAS; USA - Austin, TX"]:
        assert is_match(job("Cloud Engineer", loc)), loc


def test_any_state_code_after_a_comma_is_us():
    # real list rows (vanshb03/New-Grad-2027): states the bare-word rule didn't know
    for loc in ["Columbus, OH", "Indianapolis, IN", "Minneapolis, MN", "Madison, WI", "Peoria, IL; Tempe, AZ",
                "Kansas City, MO", "Nashville, TN"]:
        assert is_match(job("Software Engineer", loc)), loc
    for loc in ["Remote in Canada", "Toronto, ON", "Pune, MH", "Zurich, ZH", "Vancouver, BC"]:
        assert not is_match(job("Software Engineer", loc)), loc


def test_drops_leader_titles():
    assert not is_match(job("Software Engineering Technical Leader", "San Jose, California, US"))   # Cisco, 8+ years
    assert is_match(job("Software Engineer, Leadership Development Program"))


def test_full_state_names_are_us():
    # State Street "SW Engineer I – Full Stack, Officer": Workday says "Burlington Massachusetts"
    assert is_match(job("SW Engineer I - Full Stack - Officer", "Burlington Massachusetts"))
    assert is_match(job("Software Engineer", "Plano, Texas"))
    assert is_match(job("Software Engineer", "Columbus, Ohio; Pittsburgh, Pennsylvania"))
    assert not is_match(job("Software Engineer", "Toronto, Ontario"))


def test_the_sites_country_fills_in_a_place_we_cant_read():
    from recon.filters import place_unknown, with_country
    assert with_country("Corporate Office Newport", "United States of America") == "Corporate Office Newport, United States"
    assert with_country("Remote - Continental US", "United States") == "Remote - Continental US"   # Granted (Ashby): already US
    assert with_country("Remote", "US") == "Remote, United States"                                  # Lever's code
    assert with_country("Krakow", "PL") == "Krakow"                                                 # other codes add nothing
    assert with_country("Toronto, Ontario", "Canada") == "Toronto, Ontario, Canada"
    assert place_unknown("Corporate Office Newport") and not place_unknown("Bengaluru") and not place_unknown("Austin, TX")


def test_applied_ai_engineer_is_a_role():
    # Act's "Applied AI Engineer" (United States), which you applied to, was dropped as "not an engineering role"
    assert is_match(job("Applied AI Engineer", "United States"))
    assert is_match(job("Applied AI Engineer, Software Engineering – Associate"))   # BlackRock
    assert not is_match(job("Senior Applied AI Engineer"))
    assert not is_match(job("Applied AI Strategist"))   # not an engineer


def test_consultant_conversion_title_is_kept_but_a_consultant_is_not():
    # a conversion title is the engineering role itself (flagged in eligibility), not consulting
    assert classify(Job("x", "Co", "Software Engineer (Consultant Conversion)", "Plano, TX", "", None, "workday", 3))[0]
    assert classify(Job("x", "Co", "Cloud Engineer - Contractor Conversion", "Remote - USA", "", None, "workday", 3))[0]
    assert classify(Job("x", "Co", "Software Engineering Consultant", "Plano, TX", "", None, "workday", 3)) == (
        False, ["title: Consultant"])


def test_lowercase_or_is_not_oregon():
    # Instacart "Software Engineer II - Core Experience, Growth" sat in Best bets: "or" read as OR (Oregon)
    for loc in ["(Canada - Remote (ON, AB, BC, or NS Only))", "Hong Kong or Singapore", "Hybrid, Bangalore or Pune, India",
                "London or remote within the UK"]:
        assert not classify(Job("x", "Instacart", "Software Engineer II - Core Experience, Growth", loc, "", None,
                                "greenhouse", 1))[0], loc
    for loc in ["Portland, OR", "Remote - US (CA or NY)", "San Francisco, CA or Remote", "US-CA-Santa Clara"]:
        assert classify(Job("x", "Co", "Software Engineer", loc, "", None, "greenhouse", 1))[0], loc


def test_a_place_in_another_country_is_not_us_even_with_an_american_looking_word():
    # real stored locations that read as US: "CA"/"IN" as country codes, Cambridge UK, Baja California
    for loc in ["Toronto, ON, CA", "CA-Ontario-Toronto", "Brampton, Ontario, CA", "Remote - Brazil, IN",
                "Derry/LondonDerry, United Kingdom; Cambridge, United Kingdom", "Cambridge Office, United Kingdom",
                "Mexicali, Baja California, Mexico", "United Kingdom - Cambridge"]:
        assert location_status(loc) == "no", loc
    # ...but a US place listed beside them still counts, and US look-alikes stay US
    for loc in ["Cambridge, Cambridgeshire, United Kingdom; Spring, Texas, United States of America",
                "Remote - US or Canada", "United States / Canada", "Toronto Canada, San Francisco, Remote in US",
                "SEA, SF, NY, Toronto", "Indianapolis, IN", "Albuquerque, New Mexico", "Cambridge, MA",
                "Vancouver, United States of America", "New York, London, Toronto, San Francisco"]:
        assert location_status(loc) == "us", loc


def test_or_between_places_is_a_separator_in_any_case():
    # WorldQuant "Software Engineer (Java/Python)": "OR" read as Oregon, and Vietnam wasn't a known country
    job = Job("x", "WorldQuant", "Software Engineer (Java/Python)", "Hanoi OR Ho Chi Minh City", "", None, "greenhouse", 2)
    assert classify(job) == (False, ["non-US location"])
    for loc in ["Pune, IN", "Tel Aviv - IL", "Hamburg Oder Berlin, DE", "CA.ON.Toronto.191 The West Mall",
                "Jakarta or Kuala Lumpur", "Taipei / Seoul", "Dubai, UAE", "Lagos, Nigeria", "Bucharest, Romania",
                "Istanbul, Turkey", "Karachi, Pakistan", "Santiago, Chile", "Auckland, New Zealand"]:
        assert location_status(loc) == "no", loc


def test_state_codes_count_only_in_a_state_position():
    for loc in ["Portland, OR", "Remote - US (CA or NY)", "US-CA-Santa Clara", "NYC (NY), San Francisco (CA) or Paris (FR)",
                "Austin TX", "TX - Austin", "IL-Bloomington; MN-Lakeville", "Alpharetta GA 3",
                "Scottsdale AZ - Technology & Digital Commerce Center", "SEA, SF, NY, Toronto", "Columbus, OH"]:
        assert location_status(loc) == "us", loc


def test_americas_wide_remote_is_kept_with_a_location_flag():
    # Alpaca "Software Engineer - Core Trading"
    for loc in ["Remote - Americas or EU", "Remote - Americas", "North America"]:
        assert classify(Job("x", "Alpaca", "Software Engineer - Core Trading", loc, "", None, "greenhouse", 3)) == (
            True, ["location?"]), loc
    assert location_status("Remote - Latin America") == "no"
