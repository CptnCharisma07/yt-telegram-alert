#!/usr/bin/env python3
"""
News to cover: finds exam relevant news for the Drishti channels.

A fixed pipeline, the same steps every time:
  1. read headlines from the feeds and YouTube channels in sources.csv (headline, link and time only)
  2. drop noise: party politics, crime, celebrities, tributes, weather alerts, war framing, bulletins
  3. keep headlines that match a syllabus topic (TOPICS below)
  4. group the same story from different sources
  5. score it: syllabus fit, official source, number of sources, freshness
  6. check whether rivals or Drishti have already covered it on YouTube
Writes news.json. Runs after collector.py, about every 30 minutes. A failure here never stops the tracker.
"""
import csv, email.utils, html, math, os, re, sys, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import collector as K

EVERY = timedelta(minutes=28)
KEEP = timedelta(hours=60)          # how long a headline stays in play
UA = {"User-Agent": "ExamTubeTracker/1.0 (RSS reader; headlines and links only)", "Accept": "application/rss+xml, application/xml, text/xml, */*"}

# topic, GS paper, static link to teach with it, UPSC fit, PCS fit, words that must appear
TOPICS = [
    ("Constitution and Parliament", "GS2", "Bill types, Articles 107 to 111, joint sitting, privileges", 10, 8, r"constitution(al)?\b(?!\s*club)|\(?amendment\)?\s*(bill|act)|\bbill,?\s*20\d\d|\bit\s*rules\b|separate\s*state|29वां\s*राज्य|\b(lok|rajya)\s*sabha\b.*\b(pass|bill|introduc|committee|rules)|bills?\b.{0,40}\b(pass|introduc|tabled|parliament|lok sabha|rajya sabha|cleared|debate)|(pass|introduc|tabl|clear)\w*\b.{0,40}\bbills?\b|\breforms?\s+bill\b|\bgst\s+bills?\b|\bordinance\b|parliamentary\s*(committee|panel)|delimitation|anti\s*-?defection|president'?s\s*rule|collegium|governor.{0,30}\b(assent|bill|power)|संविधान|विधेयक|परिसीमन|अध्यादेश"),
    ("Judgments and rights", "GS2", "Fundamental Rights, judicial review, landmark cases", 9, 7, r"(supreme|high)\s*court.{0,60}\b(rules?|ruled|verdict|judge?ment|strikes?|upholds?|upheld|quash|right to|article|guidelines|constitution|collegium|bench)|article\s*\d{2,3}|right\s*to\s*(privacy|information|education|health|life)|\bsc\s*(rules|verdict|upholds)|सुप्रीम\s*कोर्ट.{0,40}(फैसला|निर्णय|अनुमति|रोक)|\bcji\b|chief\s*justice\s*of\s*india|\b(mtp|pocso|rti|pmla)\s*act"),
    ("Constitutional and regulatory bodies", "GS2", "Composition, appointment, removal, Articles 148, 280, 315, 324", 8, 8, r"election\s*commission(er)?s?\b.{0,50}(appoint|rule|power|roll|revision|act)|special\s*intensive\s*revision|\bcag\b.{0,40}report|finance\s*commission|\bnhrc\b|lokpal|\bcic\b|niti\s*aayog|law\s*commission|census\s*20\d\d|\bupsc\b.{0,20}(chair|member)"),
    ("Government schemes", "GS2", "Ministry, beneficiaries, funding pattern, targets", 8, 10, r"\b(pm|pradhan\s*mantri|mukhya\s*mantri|cm)[\s-]+[a-z\s]{2,30}\b(yojana|scheme|mission|abhiyan|programme)|cabinet\s*(approves?|clears?|nod|okays)|\b(launch|approv|extend|roll)\w*\b.{0,50}\b(scheme|yojana|national\s*mission|portal|policy)|\bnational\s*(mission|policy|programme)\b|(योजना|मिशन|अभियान).{0,30}(शुरू|मंजूरी|लॉन्च|शुभारंभ)|कैबिनेट.{0,30}(मंजूरी|फैसल)"),
    ("Economy and banking", "GS3", "Monetary policy tools, fiscal terms, balance of payments", 9, 8, r"\brbi\b.{0,60}(repo|policy|norms|rules|guidelines|report|bulletin|framework|liquidity|digital|ban|direct)|repo\s*rate|monetary\s*policy|\bmpc\b|liquidity\s*(crunch|deficit)|fdi\b.{0,40}(norms|limit|rules|cap|polic|eas)|\bgdp\b.{0,30}(growth|estimate|data)|(cpi|wpi|retail)\s*inflation|fiscal\s*deficit|economic\s*survey|disinvestment|\bgst\s*council|free\s*trade\s*agreement|\bfta\b|\bftas\b|trade\s*(deficit|agreement|pact)|\bmsp\b|critical\s*minerals|\bpli\s*scheme|insolvency|\bsebi\b.{0,40}(norms|rules|framework)|state\s*finances|core\s*sector|\biip\b|industrial\s*production|\bpsus?\b.{0,40}(stake|sale|bank|हिस्सेदारी)|public\s*sector\s*banks?"),
    ("Environment and biodiversity", "GS3", "Protected areas, IUCN status, Wildlife Act schedules, conventions", 10, 9, r"ramsar|tiger\s*reserve|tiger\s*(census|corridor|estimation)|biodiversity|wildlife\s*(sanctuary|act|protection|board)|national\s*park|new\s*species|species\b.{0,40}(discover|found|spotted|endangered|extinct|rediscover)|(discover|rediscover|endangered|vulnerable)\w*\b.{0,40}\bspecies|\bcop\s*-?\d{2}|climate\s*(finance|change|action|report|risk)|extreme\s*weather|\bngt\b|wetlands?|mangrove|coral|eco\s*-?sensitive|environmental?\s*(clearance|impact)|forest\s*(rights|cover|act|survey)|carbon\s*(credit|market|tax)|green\s*(hydrogen|credit)|air\s*quality\s*(norms|commission)|great\s*nicobar|ethanol|e-?waste|plastic\s*(treaty|waste)|project\s*(cheetah|elephant|tiger)|रामसर|टाइगर\s*रिजर्व|जैव\s*विविधता|अभयारण्य"),
    ("Science and technology", "GS3", "Working principle, uses, India's mission and agency", 9, 8, r"\bisro\b|gaganyaan|chandrayaan|aditya-?l1|\bnavic\b|\bspadex|satellite\s*(launch|mission|internet)|quantum\s*(mission|comput|chip|communicat)|semiconductor|small\s*modular\s*reactor|nuclear\s*(energy|reactor|bill|act|fusion)|gene\s*(editing|therapy)|crispr|\bmrna\b|genome|superconduct|gravitational|dark\s*(matter|energy)|artificial\s*intelligence\s*(act|mission|policy|govern)|\bai\s*(mission|governance|act|policy|summit)|deep\s*(sea|ocean)\s*mission|antimicrobial|nipah|mers\b|\bzoonotic|biotech|(परमाणु|nuclear)\s*(रिएक्टर|ऊर्जा|power)|इसरो|गगनयान|चंद्रयान"),
    ("International relations", "GS2", "Members, headquarters, India's stand, past agreements", 8, 6, r"\b(g20|g7|brics|quad|sco|asean|bimstec|saarc|i2u2|imec|ibsa|opcw|iaea)\b|united\s*nations|\bunsc\b|un\s*security\s*council|\bwto\b|\bimf\b|world\s*bank|(india|bharat)[\s-]+[a-z\s]{2,22}\b(sign|pact|agreement|treaty|mou|partnership|bilateral|summit|strategic)|strategic\s*partnership|extradition|\bwaters?\s*treaty|chabahar|strait\s*of|high\s*seas\s*treaty|land\s*boundary"),
    ("Reports and indices", "GS2 / GS3", "Who publishes it, India's rank, top and bottom ranks", 8, 10, r"\b(global|world|human|india|state|national)\b.{0,40}\b(index|report|outlook|survey|ranking)\s*(20\d\d|releas|:|show|\b)|\b(nfhs|plfs|sdg\s*index|asER|ncrb|nirf|wef|unep|undp|unesco|fao|who)\b.{0,50}\b(report|index|data|survey|rank)|(report|index|survey)\b.{0,25}\breleased|india\s*ranks?\b"),
    ("Art, culture and history", "GS1", "Period, features, location on map, UNESCO criteria", 8, 9, r"unesco|\bgi\s*tag|geographical\s*indication|world\s*heritage|intangible\s*cultural|archaeolog|excavat|ancient\s*(human|skeleton|site|temple|tool)|\basi\b.{0,30}(find|discover|protect|survey)|inscription|classical\s*(language|dance)|harappan|indus\s*valley|ashokan|manuscript|जीआई\s*टैग|धरोहर|पुरातत्व"),
    ("Geography and disaster management", "GS1 / GS3", "Formation, naming, map location, NDMA guidelines", 7, 8, r"cyclone\s+[a-z]+|cyclonic\s*storm|earthquake|landslide|glacial\s*lake|\bglof\b|cloudburst|volcan|el\s*ni[nñ]o|la\s*ni[nñ]a|western\s*disturbance|river\s*(link|interlink|basin|dispute)|\bdam\b.{0,30}(safety|project|dispute)|heat\s*waves?\b.{0,30}(plan|record|report)|disaster\s*(management|risk)|mine\s*(blast|disaster|collapse).{0,60}(safety|rules|rescue)|tunnel\b.{0,40}(open|longest|inaugurat)|भूकंप|चक्रवात"),
    ("Defence and internal security", "GS3", "Type, range, developer, partner country", 7, 8, r"\bdrdo\b|\bamca\b|fifth[\s-]*generation|agni-?\s*[ivp\d]|brahmos|prithvi|akash\s*(missile|prime|ng)|hypersonic|(exercise|युद्धाभ्यास)\s+[a-z]+\b.{0,40}(army|navy|air|joint|india)|joint\s*(military\s*)?exercise|ins\s+[a-z]+|submarine|tejas|theatre\s*command|\bafspa\b|\bnsa\b.{0,20}(act|invoked)|\buapa\b|naxal|left\s*wing\s*extremism|cyber\s*(security|fraud).{0,40}(centre|policy|framework|agency|norms)"),
    ("Agriculture and food", "GS3", "Cropping seasons, MSP process, food security law", 8, 9, r"minimum\s*support\s*price|\bmsp\b|\bpmfby|crop\s*(insurance|diversif)|natural\s*farming|millets?|food\s*security|\bpds\b|fertili[sz]er\s*(subsid|polic)|\burea\b|यूरिया|उर्वरक|\bnano\s*urea|\bicar\b|kisan\s*(samman|credit)|cooperative\s*(sector|society|ministry|polic)|किसान.{0,25}(योजना|समर्थन)|न्यूनतम\s*समर्थन"),
    ("Society, health and education", "GS1 / GS2", "Constitutional provisions, targets, committees", 7, 8, r"national\s*education\s*policy|\bnep\s*20|\bugc\b.{0,40}(rules|regulation|notif|bill)|fertility\s*rate|maternal\s*mortality|ayushman|malnutrition|\bposhan|women'?s?\s*reservation|caste\s*census|tribal\s*(rights|act|affairs)|\bpvtg|manual\s*scaveng|transgender|child\s*marriage|panchayat\w*\b.{0,40}(act|bill|fund|index)|labou?r\s*codes?"),
]
TOPICS = [(n, p, s, a, b, re.compile(r, re.I)) for n, p, s, a, b, r in TOPICS]

NOISE = re.compile(
    # bulletins and shows
    r"headlines|top\s*news|news\s*(punch|hour|18v|wrap|bulletin)|\blive\s*(updates?|tv|:)|\|\s*live\s*\||mid\s*day\s*prime|update\s*@|taaja\s*khabar|ताजा\s*खबर|बड़ी\s*खबरें|breaking\s*news\s*live|watch\s*live|podcast|opinion\s*poll|daily\s*quiz|"
    # party politics and personalities
    r"\bbjp\b|\bcongress\b|\baap\b|\btmc\b|\brjd\b|\bjdu\b|samajwadi|\bnda\b|india\s*bloc|rahul\s*gandhi|akhilesh|tejashwi|mamata|kejriwal|\byatra\b|\brally\b|\brow\b|slams?|hits?\s*(back|out)|takes?\s*(a\s*)?(dig|jibe)|attacks?\s+(congress|bjp|centre|modi|govt)|बीजेपी|कांग्रेस|निशाना|तंज|चुनाव\s*(प्रचार|से)|यात्रा\s*(शुरू|का)|विवादित\s*बयान|"
    # crime, accident, celebrity, tribute, sport, weather alert
    r"\bmurder|\brape|\bkill(s|ed|ing)\b|\bstabb|behead|encounter|arrest|gangster|\bshot\s*dead|suicide|accident|crash\b|\bactor|actress|bollywood|bachchan|\bkhan\b.{0,20}(film|movie)|box\s*office|wedding|birth\s*anniversary|tributes?|jayanti|जयंती|हत्या|एनकाउंटर|गिरफ्तार|वसूली|ठगी|\bscam\b|"
    r"\bipl\b|\bodi\b|\bt20|cricket|football|weather\s*(update|today|news)|imd\s*(alert|issues)|rain\s*alert|मौसम|कोहरा|कोहरे|christmas|new\s*year\s*(party|celebr)|horoscope|राशिफल|"
    # markets and personal finance
    r"stocks?\s*to|sensex|nifty|share\s*price|\bipo\b|gold\s*(price|rate)|which\s*(fd|fund|stock)|interest\s*rate\s*could|who\s*won\s*and\s*lost|money\s*market\s*operations|auction\s*(result|of)|treasury\s*bills?|underwriting|government\s*stock|reserve\s*money|"
    # war framing
    r"\bceasefire\b|\btruce\b|air\s*strikes?|missile\s*attack|\bhamas\b|\bzelensky|\bputin\b.{0,30}(warn|threat)|world\s*war", re.I)
# A hard fact that makes a noisy headline worth keeping anyway
RESCUE = re.compile(r"supreme\s*court\s*(rules|upholds|strikes)|\bbill\s*(passed|introduced|2\d{3})|act,?\s*(19|20)\d\d|ramsar|unesco|\bgi\s*tag", re.I)

STATE = [("BPSC", r"\bbihar|patna|nitish|samrat|बिहार|पटना"), ("JPSC", r"jharkhand|ranchi|झारखंड|रांची"), ("UPPCS", r"uttar\s*pradesh|\bup\s+(govt|government|cabinet|budget|assembly|cm)|lucknow|ayodhya|varanasi|prayagraj|noida|उत्तर\s*प्रदेश|यूपी|लखनऊ"),
         ("RAS", r"rajasthan|jaipur|jodhpur|udaipur|राजस्थान|जयपुर"), ("MPPSC", r"madhya\s*pradesh|bhopal|indore|\bmp\s+(govt|government|cabinet|budget)|मध्य\s*प्रदेश|भोपाल"), ("HCS", r"haryana|gurugram|हरियाणा"), ("MPSC", r"maharashtra|mumbai|pune\b|nagpur|महाराष्ट्र|मुंबई")]
STATE = [(e, re.compile(r, re.I)) for e, r in STATE]
STATE_MATTER = re.compile(r"cabinet|budget|scheme|yojana|policy|\bact\b|\bbill\b|gi\s*tag|sanctuary|national\s*park|ramsar|tiger|economic\s*survey|investment|expressway|airport|\bdam\b|canal|corridor|heritage|excavat|first\s*(in|state)|district|panchayat|tribal|festival|mela\b|governor|high\s*court|योजना|कैबिनेट|बजट|नीति|जिला|मंजूरी|परियोजना|मेला|राज्यपाल", re.I)
HOME_FOR = {"UPSC": "Drishti IAS and English", "BPSC": "BPSC & JPSC", "JPSC": "BPSC & JPSC", "UPPCS": "UPPCS", "RAS": "RAS", "MPPSC": "MPPSC", "HCS": "Haryana PCS", "MPSC": "Maharashtra MPSC"}
WEIGHT = {"official": 3, "paper": 2, "tv": 1}


def read(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
        return r.read()


def when(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:          # Indian government feeds leave the zone out
        d = d.replace(tzinfo=K.IST)
    return d.astimezone(timezone.utc)


def from_rss(src):
    raw = read(src["address"])
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        root = ET.fromstring(re.sub(rb"&(?!#?\w+;)", b"&amp;", raw.strip()))
    out = []
    for e in root.iter():
        if e.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f = {}
        for c in e:
            k = c.tag.split("}")[-1]
            f.setdefault(k, (c.text or "").strip() or c.get("href") or "")
        t = html.unescape(re.sub(r"<[^>]+>", "", f.get("title", ""))).strip()
        if t and f.get("link", "").startswith("http"):
            out.append((t, f["link"], when(f.get("pubDate") or f.get("published") or f.get("updated") or f.get("date"))))
    return out


def from_youtube(src):
    if K.KEY:
        r = K.api("playlistItems", part="snippet", playlistId="UU" + src["address"][2:], maxResults=50)
        return [(html.unescape(i["snippet"]["title"]), "https://www.youtube.com/watch?v=" + i["snippet"]["resourceId"]["videoId"], when(i["snippet"]["publishedAt"])) for i in r.get("items", [])]
    return [(x["t"], "https://www.youtube.com/watch?v=" + x["id"], when(x["p"])) for x in K.rss("UU" + src["address"][2:])]


def judge(title, scope=""):
    """What a headline is worth to the exam, or None. {topic, paper, static, upsc, pcs, exams}"""
    if len(title) < 22 or (NOISE.search(title) and not RESCUE.search(title)):
        return None
    hits = [t for t in TOPICS if t[5].search(title)]
    states = [e for e, r in STATE if r.search(title)]
    if scope and scope not in states and not states:
        states = [scope]
    if not hits:
        # state news needs a state and something of substance, not just the state's name
        if states and any(r.search(title) for e, r in STATE if e in states) and STATE_MATTER.search(title):
            return {"topic": "State affairs", "paper": "State GK", "static": "District, department, state budget and past schemes", "upsc": 2, "pcs": 7, "exams": states}
        return None
    best = max(hits, key=lambda t: t[3] + t[4])
    up, pc = max(t[3] for t in hits), max(t[4] for t in hits)
    bait = 3 if K.VIEW_BAIT.search(title) and not re.search(r"act|bill|court|treaty", title, re.I) else 0
    return {"topic": best[0], "paper": best[1], "static": best[2], "upsc": max(0, up - bait - (2 if scope and states == [scope] else 0)), "pcs": max(0, pc - bait), "exams": states}


def words(title):
    """Rare words of a headline. In a mixed Hindi and English title only the English names are compared."""
    w = K.words_of(title)
    latin = {x for x in w if re.match(r"[a-z]", x)}
    return latin if len(latin) >= 3 else w


def group(items):
    """Same story from different sources, by the rare words the headlines share."""
    docs = [(i, words(i["t"])) for i in items]
    df = {}
    for _, w in docs:
        for x in w:
            df[x] = df.get(x, 0) + 1
    n = len(docs) + 1
    wt = lambda w: sum(math.log(n / df.get(x, 1)) + .5 for x in w)
    def alike(a, b):
        both = a & b
        if len(both) < 2:
            return 0
        whole = 2 * wt(both) / max(.1, wt(a) + wt(b))
        part = wt(both) / max(.1, min(wt(a), wt(b)))      # a short headline inside a longer or bilingual one
        return max(whole, part * .95 if len(both) >= 3 else 0)
    docs.sort(key=lambda d: (-WEIGHT[d[0]["k"]], -len(d[1])))
    out = []
    for i, w in docs:
        best, score = None, 0
        for c in out:
            s = max(alike(w, cw) for _, cw in c)
            if s > score:
                best, score = c, s
        if best is not None and score >= .42:
            best.append((i, w))
        else:
            out.append([(i, w)])
    return out


def covered(words, pool):
    """YouTube uploads whose title is about the same story."""
    hit = []
    for v, w in pool:
        both = w & words
        if len(both) >= 3 or (len(both) >= 2 and 2 * len(both) / max(1, len(w) + len(words)) >= .34):
            hit.append(v)
    return hit


def build(items, videos, by_cid):
    recent = [(v, words(v["t"])) for v in videos.values() if v["c"] in by_cid and v.get("ls") != "upcoming" and K.age(v) <= timedelta(days=6)]
    recent = [(v, w) for v, w in recent if len(w) >= 2]
    out = []
    for c in group(items):
        its, names = [i for i, _ in c], {}
        for i in sorted(its, key=lambda i: -WEIGHT[i["k"]]):
            names.setdefault(i["s"], i)
        lead = its[0]
        kinds = {i["k"] for i in its}
        solid = "official" in kinds or "paper" in kinds
        if not solid and len(names) < 2:
            continue                                  # one TV headline alone is never a recommendation
        up, pc = max(i["j"]["upsc"] for i in its), max(i["j"]["pcs"] for i in its)
        exams = sorted({e for i in its for e in i["j"]["exams"]})
        j = max((i["j"] for i in its), key=lambda j: j["upsc"] + j["pcs"])
        fit = max(up, pc)
        if fit < 7:
            continue
        first, last = min(i["p"] for i in its), max(i["p"] for i in its)
        hrs = (K.NOW - K.parse(last)).total_seconds() / 3600
        score = fit * 6 + (10 if "official" in kinds else 0) + min(15, 5 * (len(names) - 1)) + max(0, 10 - hrs / 4)
        every = set().union(*(w for i, w in c if WEIGHT[i["k"]] >= 2)) or c[0][1]
        v = covered(c[0][1], recent) or (covered(every, recent) if len(c) > 1 else [])
        ours = [x for x in v if by_cid[x["c"]]["brand"] == K.HOME]
        rivals = sorted({by_cid[x["c"]]["brand"] for x in v} - {K.HOME})
        exam_list = (["UPSC"] if up >= 7 else []) + exams
        if not exam_list:
            exam_list = ["State PCS"]
        out.append({"id": re.sub(r"\W+", "", lead["u"])[-40:], "t": lead["t"][:180], "topic": j["topic"], "paper": j["paper"], "static": j["static"], "upsc": up, "pcs": pc, "exams": exam_list,
                    "for": list(dict.fromkeys(HOME_FOR.get(e, "UPPCS, BPSC, RAS and MPPSC") for e in exam_list)), "score": round(min(100, score)), "first": first, "last": last,
                    "src": [{"n": s, "k": i["k"], "u": i["u"]} for s, i in list(names.items())[:8]], "ns": len(names), "off": "official" in kinds,
                    "rivals": rivals[:8], "vids": [x["id"] for x in sorted(v, key=lambda x: -(x.get("v") or 0))[:4]], "ours": [x["id"] for x in ours][:3]})
    out.sort(key=lambda s: (-s["score"], s["first"]))
    return out[:120]


def main():
    old = K.load("news.json", {})
    if "--force" not in sys.argv and old.get("updated") and K.NOW - K.parse(old["updated"]) < EVERY:
        print("News: scanned recently, skipping."); return
    with open(os.path.join(K.HERE, "sources.csv"), encoding="utf-8-sig") as f:
        sources = [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f) if r.get("address")]
    keep = {i["u"]: i for i in old.get("items", []) if K.NOW - K.parse(i["p"]) <= KEEP}
    health, seen = [], 0
    for s in sources:
        prev = next((h for h in old.get("health", []) if h["n"] == s["name"] and h["a"] == s["address"]), {})
        h = {"n": s["name"], "a": s["address"], "k": s["kind"], "ok": False, "got": 0, "last": prev.get("last")}
        try:
            got = (from_youtube if s["type"] == "youtube" else from_rss)(s)
            h["ok"], h["got"] = bool(got), len(got)
            for t, u, p in got:
                p = p or K.NOW
                if not timedelta(0) - timedelta(hours=1) <= K.NOW - p <= KEEP:
                    continue
                seen += 1
                j = judge(t, s.get("exam", ""))
                if j:
                    keep[u] = {"t": t, "u": u, "p": K.iso(min(p, K.NOW)), "s": s["name"], "k": s["kind"], "j": j}
            if got:
                h["last"] = K.NOW_ISO
        except Exception as e:
            h["err"] = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else "Not a feed" if isinstance(e, ET.ParseError) else "Refused" if isinstance(e, RuntimeError) else "No answer"
        health.append(h)
    for i in list(keep.values()):               # rules may have changed since the last run
        j = judge(i["t"], next((s.get("exam", "") for s in sources if s["name"] == i["s"]), ""))
        if j: i["j"] = j
        else: keep.pop(i["u"])
    videos = {v["id"]: v for v in K.load("videos.json", {"videos": []})["videos"]}
    by_cid = {c["id"]: c for c in K.load_channels()}
    stories = build(list(keep.values()), videos, by_cid)
    K.save("news.json", {"updated": K.NOW_ISO, "scanned": seen, "kept": len(keep), "health": health, "stories": stories, "items": sorted(keep.values(), key=lambda i: i["p"], reverse=True)[:900]})
    if K.quota:
        meta = K.load("meta.json", {}); meta["quota_used"] = meta.get("quota_used", 0) + K.quota; K.save("meta.json", meta)
    print(f"News: {sum(h['ok'] for h in health)} of {len(health)} sources read, {seen} recent headlines, {len(keep)} exam relevant, {len(stories)} stories.")
    for h in health:
        if not h["ok"]: print("  not read:", h["n"], h.get("err", "empty"))


if __name__ == "__main__":
    main()
