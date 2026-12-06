"""Rule-based job filter (the "bouncer"). Fast, free, no AI."""
import re
from recon.models import Job

# 1. Role: title must name an engineering role...
ROLE = re.compile(
    r"software|\bswe\b|\bsde\b|full[\s-]?stack|backend|back[\s-]end|frontend|front[\s-]end|"
    r"\bcloud\b|platform|infrastructure|forward deployed|applied ai|devops|site reliability|\bsre\b",
    re.I,
)
# ...and must actually be an engineer/developer (drops "FP&A Analyst, Cloud Finance")
ENG = re.compile(r"engineer|developer|\bswe\b|\bsde\b|\bsre\b", re.I)

# 2. Drop students ("NVIDIA 2027 Internships: Software Engineering"; "Internal Tools" stays) ...
STUDENT = re.compile(r"\b(interns?|internships?|co-?ops?)\b", re.I)
# ...seniority and non-engineering titles
EXCLUDE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|leader|manager|manger|director|head of|architect|distinguished|"   # "Manger": Deloitte's typo
    r"vice president|vp|"   # bank titles: a VP is mid-career (Goldman Sachs, BNY)
    r"technical leadership|engineer leadership|"   # Meta's senior track ("Leadership Development Program" stays)
    r"iii|iv|phd|high school|apprentice|"
    r"sales|account executive|recruiter|marketing|analyst|consultant|strategist|"
    r"solutions engineer|partner|electrical|mechanical|hardware|support engineer|"
    r"quality assurance|\bqa\b|test engineer|contract|ftc|temporary|data center|"
    # specialty tracks (ML hardware, OS, devices) - not general SWE
    r"compilers?|accelerators?|kernel|silicon|firmware|embedded|robotics|consumer devices|"
    r"tpus?|gpus?|hpc|rdma)\b"
    # levels 3+ (Netflix: 5 senior, 6 staff), also "Engineering 5" and "Engineer in Test 5"
    r"|engineer(ing)?(\s+in\s+test)?\s*[-–—]?\s*[3-9]\b|\bl[5-9]\b",
    re.I,
)

# ...but a title for converting a current consultant or contractor to an employee is a real
# engineering role (flagged by recon/eligibility.py, not dropped)
CONVERSION = re.compile(r"\b(consultant|contractor)[\s-]+(to[\s-]+(hire|fte|employee)[\s-]+)?conversion\b", re.I)

# 3. Location
US = re.compile(
    r"united states|\busa?\b|us[\s-]remote|remote[\s-]*(in\s+)?(us|usa|united states)|"
    r"new york|nyc|san francisco|\bsf\b|seattle|\bsea\b|boston|austin|chicago|denver|atlanta|"
    r"los angeles|bay area|mountain view|palo alto|menlo park|sunnyvale|san jose|bellevue|"
    r"washington|cambridge|san diego|norfolk|kitsap|fayetteville|"
    # bare state codes: STATE_AT below, only in a state's position
    # full state names: Workday's "Burlington Massachusetts" (State Street) read as non-US without them
    r"\b(alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|district of columbia|"
    r"florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|"
    r"massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|"
    r"new jersey|new mexico|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
    r"south carolina|south dakota|tennessee|texas|utah|vermont|virginia|wisconsin|wyoming)\b",
    re.I,
)
NON_US = re.compile(
    r"india|bangalore|bengaluru|hyderabad|pune|brazil|canada|toronto|vancouver|montreal|"
    r"london|\buk\b|united kingdom|ireland|dublin|germany|berlin|munich|france|paris|"
    r"japan|tokyo|korea|seoul|singapore|australia|sydney|mexico|poland|spain|netherlands|"
    r"amsterdam|israel|tel aviv|china|emea|apac|latam",
    re.I,
)

# Workday's "ESP - MD - LAS ROZAS": a leading ISO country code, then region and city. Checked
# before the US words, or "MD" reads as Maryland. Listed codes only: "RTP - ..." and "NYC - ..."
# are US city codes in the same spot.
COUNTRY_CODE = re.compile(
    r"^\s*(ARE|ARG|AUS|AUT|BEL|BGR|BRA|CAN|CHE|CHL|CHN|COL|CRI|CZE|DEU|DNK|EGY|ESP|EST|FIN|FRA|GBR|GRC|"
    r"HKG|HRV|HUN|IDN|IND|IRL|ISR|ITA|JPN|KEN|KOR|LTU|LUX|LVA|MAR|MEX|MYS|NGA|NLD|NOR|NZL|PAK|PER|PHL|"
    r"POL|PRT|QAT|ROU|SAU|SGP|SRB|SVK|SVN|SWE|THA|TUR|TWN|UKR|URY|VNM|ZAF)\s*[-–,|/]")

# Vague locations: keep, but flag ("Hybrid; In-Office" counts too)
VAGUE_WORD = r"(n/?a|na|hybrid|in-office|distributed|remote|tbd|multiple locations)"
VAGUE = re.compile(rf"^\s*({VAGUE_WORD}(\s*[;,/|]\s*{VAGUE_WORD})*)?\s*$", re.I)
# Cloudflare puts the real city in the description: "Available Locations: London About ..."
AVAILABLE = re.compile(
    r"Available Locations?:\s*(.{1,100}?)(?=\s+(?:About|What|We|We're|Our|The|Role)\b|\n|$)")
CONNECTOR = re.compile(r"\s(?:or|and)\s")   # lowercase only, so "Portland, OR" survives
SECURITY_ONLY = re.compile(r"security engineer", re.I)

# 4. Flags: keep the job, but mark it for a closer look (seed of Lane C)
GOV = re.compile(r"us government|\busg\b|\bgov\b|federal|public sector|defense|\bintel\b", re.I)


# Two-letter state codes, only where a state goes: after a comma ("Portland, OR"), after "US-"
# ("US-CA-Santa Clara"), in parentheses ("NYC (NY)"), first before a dash ("TX - Austin",
# "MN-Lakeville"), before a dash or a number ("Scottsdale AZ - Technology Center", "Alpharetta GA 3")
# or last in a place ("Austin TX"). Never between words: WorldQuant's "Hanoi OR Ho Chi Minh City" read
# "OR" as Oregon, Instacart's "(ON, AB, BC, or NS Only)" read "or".
STATES = (r"AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
          r"NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY")
STATE_AT = re.compile(rf"(?:,\s*|\bUS[-\s]|\(\s*)(?:{STATES})\b|^\s*(?:{STATES})\s*[-–]|"
                      rf"\b(?:{STATES})(?:\s+[-–]\s|\s+\d)|\b(?:{STATES})\s*\)?\s*$")

# A listed place that names another country (or one of its big cities) is that country, even when a
# word in it looks American: Pinterest "Toronto, ON, CA", Viasat "Remote - Brazil, IN", AVEVA "Cambridge,
# United Kingdom", Bluelight "Mexicali, Baja California, Mexico". Unless it also names the US plainly
# ("United States / Canada"). Cities that share a name with a US city (Vancouver, Dublin, Paris, Warsaw,
# Melbourne, Rome, Geneva, Cairo, Athens, Lima, Birmingham, ...) are left out.
FOREIGN_WORDS = (
    # countries
    r"canada|united\s+kingdom|uk|great\s+britain|england|scotland|wales|northern\s+ireland|ireland|india|"
    r"(?<!new\s)mexico|brazil|germany|france|spain|portugal|italy|netherlands|belgium|luxembourg|switzerland|"
    r"austria|sweden|norway|denmark|finland|iceland|poland|czech(?:ia|\s+republic)?|slovakia|hungary|romania|"
    r"bulgaria|serbia|croatia|slovenia|bosnia|montenegro|albania|north\s+macedonia|macedonia|greece|cyprus|"
    r"malta|ukraine|belarus|lithuania|latvia|estonia|moldova|russia|turkey|t[uü]rkiye|israel|uae|"
    r"united\s+arab\s+emirates|saudi\s+arabia|qatar|bahrain|kuwait|oman|egypt|morocco|tunisia|nigeria|kenya|"
    r"ghana|ethiopia|rwanda|uganda|south\s+africa|pakistan|bangladesh|sri\s+lanka|nepal|china|hong\s+kong|"
    r"taiwan|japan|korea|singapore|malaysia|indonesia|thailand|vietnam|viet\s+nam|philippines|cambodia|"
    r"australia|new\s+zealand|argentina|chile|peru|colombia|ecuador|uruguay|paraguay|bolivia|venezuela|"
    r"costa\s+rica|panama|guatemala|honduras|el\s+salvador|nicaragua|dominican\s+republic|jamaica|"
    r"armenia|azerbaijan|kazakhstan|uzbekistan|"
    # provinces and regions
    r"ontario|british\s+columbia|alberta|quebec|nova\s+scotia|manitoba|saskatchewan|emea|apac|latam|"
    r"latin\s+america|south\s+america|central\s+america|europe|eu|"
    # big cities without a well-known US namesake
    r"hanoi|ho\s+chi\s+minh(?:\s+city)?|saigon|da\s+nang|bangalore|bengaluru|hyderabad|pune|chennai|mumbai|"
    r"gurgaon|gurugram|noida|new\s+delhi|kolkata|ahmedabad|toronto|montreal|montr[eé]al|calgary|edmonton|"
    r"mississauga|munich|m[uü]nchen|frankfurt|hamburg|tokyo|osaka|seoul|taipei|shanghai|beijing|shenzhen|"
    r"guangzhou|hangzhou|kuala\s+lumpur|jakarta|bangkok|manila|dubai|abu\s+dhabi|riyadh|doha|lagos|nairobi|"
    r"cape\s+town|johannesburg|istanbul|ankara|krak[oó]w|wroc[lł]aw|gda[nń]sk|prague|praha|budapest|bucharest|"
    r"cluj|belgrade|sofia|kyiv|kiev|lviv|kharkiv|tallinn|vilnius|riga|amsterdam|rotterdam|madrid|barcelona|"
    r"lisbon|milan|z[uü]rich|stockholm|oslo|copenhagen|helsinki|tel\s+aviv|haifa|karachi|lahore|islamabad|"
    r"dhaka|colombo|s[aã]o\s+paulo|rio\s+de\s+janeiro|buenos\s+aires|bogot[aá]|medell[ií]n|mexico\s+city|"
    r"guadalajara|monterrey|auckland|sydney|edinburgh|glasgow|belfast|mexicali|tijuana")
FOREIGN = re.compile(rf"\b({FOREIGN_WORDS})\b|(?-i:\b(ON|BC|AB|QC|NS)\b,?\s*CA\b)", re.I)
NON_US = re.compile(rf"{NON_US.pattern}|\b({FOREIGN_WORDS})\b", re.I)   # place_unknown, recon/add.py
US_PLAIN = re.compile(
    r"united\s+states|\busa\b|(?-i:\bU\.?S\.?\b)|\bus[\s-]remote|remote[\s-]*(in\s+)?(the\s+)?(us|usa)\b|"
    r"new\s+york|nyc|san\s+francisco|seattle|boston|austin|chicago|denver|atlanta|los\s+angeles|bay\s+area|"
    r"mountain\s+view|palo\s+alto|menlo\s+park|sunnyvale|san\s+jose|bellevue|san\s+diego|(?-i:\bSF\b|\bSEA\b)", re.I)
# Americas-wide remote ("Remote - Americas", "North America"): may include the US, so kept and flagged
AMERICAS = re.compile(r"\b(north\s+america|(the\s+)?americas|(?-i:AMER|NORAM|NAMER))\b", re.I)
# one place each, separators in any case: "Hanoi OR Ho Chi Minh City", "Hong Kong or Singapore",
# "United States / Canada", "Austin, TX, United States; London, United Kingdom"
PLACES = re.compile(r"[;|/]|\s+or\s+", re.I)


def us_place(part: str) -> bool:
    return bool(US.search(part) or STATE_AT.search(part)) and (bool(US_PLAIN.search(part)) or not FOREIGN.search(part))


def location_status(loc: str) -> str:
    """'us' = names a US place, 'americas' = Americas-wide (may include the US: kept, flagged),
    'vague' = no real place given, 'no' = somewhere else."""
    loc = loc or ""
    parts = loc.split(";")
    if parts and all(COUNTRY_CODE.match(p) for p in parts):
        return "no"
    loc = ";".join(p for p in parts if not COUNTRY_CODE.match(p))   # a US place elsewhere still wins
    places = PLACES.split(loc)
    if any(us_place(p) for p in places):
        return "us"              # any US place wins, even if Toronto is also listed
    if any(AMERICAS.search(p) and not FOREIGN.search(p) for p in places):
        return "americas"
    if VAGUE.match(loc):
        return "vague"
    return "no"                  # allowlist: unknown cities are treated as non-US


US_COUNTRY = re.compile(r"^\s*(us|usa|u\.s\.a?\.?|united states( of america)?)\s*$", re.I)


def with_country(location: str, country: str | None) -> str:
    """The location with the site's own country field added when the text names no US place:
    PL Marketing's Workday "Corporate Office Newport" + "United States of America". Country codes
    other than the US add nothing (an unknown place already counts as non-US)."""
    location = location or ""
    country = (country or "").strip()
    if US_COUNTRY.match(country):
        country = "United States"
    elif len(country) <= 3:
        return location
    if not country or location_status(location) in ("us", "americas") or country.lower() in location.lower():
        return location
    return f"{location}, {country}" if location.strip() else country


def place_unknown(location: str) -> bool:
    """Names no place we know, US or not ("Corporate Office Newport"): the site's country decides."""
    return location_status(location) == "no" and not NON_US.search(location or "") and not any(
        COUNTRY_CODE.match(p) for p in (location or "").split(";"))


def title_passes(job: Job) -> bool:
    """The title rules alone: would this job match if it were in the US?"""
    return classify(Job(job.job_id, job.company, job.title, "United States", "", None, job.source, job.tier))[0]


def classify(job: Job) -> tuple[bool, list[str]]:
    """Returns (keep, flags). A dropped job's flags hold why: ["title: Sr"] (the word that dropped it),
    ["intern/co-op"], ["non-US location"], or ["title"] (not an engineering role)."""
    t = job.title
    if not (ROLE.search(t) and ENG.search(t)):
        return False, ["title"]
    if STUDENT.search(t):
        return False, ["intern/co-op"]
    if m := EXCLUDE.search(CONVERSION.sub(" ", t)):   # "(Consultant Conversion)" isn't a consultant role
        return False, [f"title: {m.group(0).strip()}"]
    if SECURITY_ONLY.search(t) and not re.search(r"software", t, re.I):
        return False, ["title"]
    loc = location_status(job.location)
    if loc == "vague":
        m = AVAILABLE.search(job.description or "")
        if m:
            loc = location_status(CONNECTOR.sub("; ", m.group(1)))
    if loc == "no":
        return False, ["non-US location"]
    flags = []
    if loc in ("vague", "americas"):
        flags.append("location?")
    if GOV.search(t):
        flags.append("gov/clearance?")
    return True, flags


def is_match(job: Job) -> bool:
    return classify(job)[0]
