"""YouTube tracker: dashboard data + Telegram alerts, in one run.

Every run:
  1. finds new long videos and live streams (never Shorts) from each channel's
     "videos" (UULF) and "live streams" (UULV) playlists
  2. refreshes stats with the YouTube Data API (if YOUTUBE_API_KEY is set)
  3. records views gained per channel per day (split at midnight IST), views at 24h, and short-term growth
  3b. tags each title with its exams and format, and groups the same story across channels
  4. sends Telegram alerts for new uploads, scheduled lives, lives that started, and exam updates we missed
  5. writes everything to DATA_DIR (the "data" branch on GitHub)

Files in DATA_DIR:
  meta.json      last update time, API quota used          (tiny, polled by the page)
  channels.json  channels with brand, exams, subscribers    (small)
  videos.json    lean list of uploads from the last 60 days
  daily.json     views gained per channel per IST day (video, live)
  split.json     the same views by exam and type: [video, short news stream, class]
  stories.json   exam updates and news stories grouped across channels, with exam fit
  details.json   description and tags, loaded only when a video is opened
  history.json   view snapshots for the last 7 days, loaded only for the chart
  alerts.json    which uploads were already sent to Telegram

Env vars: YOUTUBE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, DATA_DIR

Usage:
  python collector.py             normal run
  python collector.py --dry-run   print alerts instead of sending them (data is still saved)
  python collector.py --test      send one Telegram test message
  python collector.py --chat-id   show chat ids of people who messaged the bot
"""
import csv, html, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request
import concurrent.futures as cf
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR", os.path.join(HERE, "data-store"))
KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

RETAIN = timedelta(days=60)        # uploads kept on the dashboard
HIST_KEEP = timedelta(days=7)      # view snapshots kept for charts
DAILY_KEEP = 90                    # days of views-gained totals
ALERT_MAX_AGE = timedelta(days=2)  # never alert on anything older (prevents floods)
UPCOMING_TTL = timedelta(days=10)  # stop waiting for a scheduled stream after this
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime.now(timezone.utc)
NOW_ISO = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1"}
quota = 0


class NotFound(Exception):
    pass


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def get(url, timeout=25):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def api(path, **params):
    """One YouTube Data API call (1 quota unit). Raises NotFound on 404, RuntimeError on refusal."""
    global quota
    params["key"] = KEY
    url = f"https://www.googleapis.com/youtube/v3/{path}?{urllib.parse.urlencode(params)}"
    last = ""
    for _ in range(3):
        quota += 1
        try:
            return json.loads(get(url))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:300]
            if e.code == 404:
                raise NotFound(body)
            if e.code in (400, 403):
                raise RuntimeError(f"YouTube API {path} refused ({e.code}): {body}")
            last = f"HTTP {e.code}"
        except Exception as e:
            last = str(e)
        time.sleep(2)
    raise RuntimeError(f"YouTube API {path} failed: {last}")


def load(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(name, obj):
    os.makedirs(DATA, exist_ok=True)
    tmp = os.path.join(DATA, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(DATA, name))


def load_channels():
    with open(os.path.join(HERE, "channels.csv"), encoding="utf-8") as f:
        return [{"id": r["channel_id"].strip(), "name": r["name"].strip(), "brand": (r.get("brand") or "Other").strip(),
                 "exams": [e.strip() for e in (r.get("exams") or "").split(";") if e.strip()]}
                for r in csv.DictReader(f) if r.get("channel_id")]


def rss(playlist):
    try:
        xml = get(f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist}")
    except Exception:
        return []
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        g = lambda p: (re.search(p, e) or [None, None])[1]
        vid, pub = g(r"<yt:videoId>([^<]+)"), g(r"<published>([^<]+)")
        if vid and pub:
            out.append({"id": vid, "t": html.unescape(g(r"<title>([^<]*)") or ""), "p": iso(parse(pub)),
                        "v": int(g(r'<media:statistics views="(\d+)"') or 0), "l": int(g(r'<media:starRating count="(\d+)"') or 0)})
    return out


def scrape_live(video_id):
    """Fallback when there is no API key: read the watch page. Returns (state or None, scheduled start)."""
    try:
        page = get(f"https://www.youtube.com/watch?v={video_id}")
    except Exception:
        return None, None
    m = re.search(r'"scheduledStartTime":"(\d+)"', page)
    start = datetime.fromtimestamp(int(m.group(1)), timezone.utc) if m else None
    if '"isLiveNow":true' in page:
        return "live", start
    if '"isUpcoming":true' in page or '"upcomingEventData"' in page:
        return "upcoming", start
    if '"isLiveNow":false' in page:
        return "ended", start
    return None, start


def duration(s):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def air_time(v):
    return v.get("as") or v.get("ss") or v["p"]


def age(v):
    return NOW - parse(air_time(v))


def ist_day(dt):
    return dt.astimezone(IST).strftime("%Y-%m-%d")


# ---------------- Telegram ----------------
def tg(method, params):
    data = urllib.parse.urlencode(params).encode()
    for _ in range(5):
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = json.loads(e.read() or b"{}")
            if e.code == 429:
                time.sleep(body.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            if method == "sendPhoto" and e.code == 400:  # thumbnail not ready -> send as text
                p = dict(params); p["text"] = p.pop("caption"); p.pop("photo")
                return tg("sendMessage", p)
            raise RuntimeError(f"Telegram {method} failed: {e.code} {body}")
        except Exception:
            time.sleep(3)
    raise RuntimeError(f"Telegram {method} failed after retries")


def tag(s):
    return "#" + re.sub(r"[^\w]", "", s.replace("&", "and"))


HOME = os.environ.get("HOME_BRAND", "Drishti")
LAUNCH = re.compile(r"batch|launch|admission|foundation|course|enrol|discount|offer|scholarship|demo class|orientation", re.I)


def build_summary(videos, by_cid, day_gains, today):
    """Evening Telegram digest: home brand's rank, leaders, top uploads today, launches."""
    brand = {}
    for cid, (gv, gl) in day_gains.items():
        if cid in by_cid:
            b = by_cid[cid]["brand"]; brand[b] = brand.get(b, 0) + gv + gl
    total = sum(brand.values()) or 1
    ranked = sorted(brand.items(), key=lambda x: -x[1])
    rank = next((i + 1 for i, (b, _) in enumerate(ranked) if b == HOME), None)
    fmt = lambda x: f"{x / 1e5:.1f} L" if x >= 1e5 else f"{x / 1e3:.1f}K" if x >= 1e3 else str(x)
    lines = [f"🌙 <b>Daily summary · {datetime.strptime(today, '%Y-%m-%d').strftime('%d %b')}</b>", ""]
    if rank:
        lines.append(f"<b>{html.escape(HOME)}</b>: #{rank} of {len(ranked)} brands · {brand[HOME] / total:.1%} of views gained ({fmt(brand[HOME])})")
    lines.append("Leaders: " + " · ".join(f"{html.escape(b)} {v / total:.0%}" for b, v in ranked[:3]))
    todays = [v for v in videos.values() if v.get("gd") == today and v.get("gt")]
    top = sorted(todays, key=lambda v: -v["gt"])[:5]
    if top:
        lines += ["", "<b>Most views gained today</b>"]
        for v in top:
            ch = by_cid.get(v["c"], {})
            lines.append(f"• <a href=\"https://youtu.be/{v['id']}\">{html.escape(v['t'][:70], quote=False)}</a> · {html.escape(ch.get('brand', ''))} · +{fmt(v['gt'])}")
    new_today = [v for v in videos.values() if ist_day(parse(air_time(v))) == today and v.get("ls") != "upcoming"]
    launches = [v for v in new_today if LAUNCH.search(v["t"])]
    lines += ["", f"Uploads today: {len(new_today)} ({sum(1 for v in new_today if v['k'] == 'live')} lives)"]
    if launches:
        lines.append("<b>Batch / course launches</b>")
        for v in launches[:5]:
            lines.append(f"• {html.escape(by_cid.get(v['c'], {}).get('brand', ''))}: <a href=\"https://youtu.be/{v['id']}\">{html.escape(v['t'][:70], quote=False)}</a>")
    return "\n".join(lines)


def caption(kind, v, ch):
    prem = v["k"] == "video"
    head = {"video": "🎥 <b>New video</b>", "live": "🎬 <b>PREMIERE NOW</b>" if prem else "🔴 <b>LIVE NOW</b>",
            "upcoming": "⏰ <b>Premiere scheduled</b>" if prem else "⏰ <b>Live scheduled</b>", "stream": "🔴 <b>Live stream</b>",
            "breakout": "🚀 <b>Breakout</b>", "update": "📣 <b>Exam update we have not covered</b>"}[kind]
    url = f"https://www.youtube.com/watch?v={v['id']}"
    extra = []
    if kind == "breakout":
        hrs = max(1, int(age(v).total_seconds() // 3600))
        extra.append(f"👁 {v.get('v', 0):,} views in {hrs}h · about {v.get('_ratio', 0):.1f}× this channel's usual")
    if kind == "update":
        s = v["_story"]
        extra.append(f"📌 {html.escape(s['exam'])}: {s['event']} · {s['n']} uploads, {s['views']:,} views\n🏷 Covered by {html.escape(', '.join(s['brands'][:6]), quote=False)}")
    if kind == "upcoming" and v.get("ss"):
        extra.append("🕒 " + parse(v["ss"]).astimezone(IST).strftime("%d %b, %I:%M %p IST"))
    if kind == "live" and v.get("cv"):
        extra.append(f"👁 {v['cv']:,} watching")
    if kind == "video" and v.get("d"):
        m, s = divmod(v["d"], 60); h, m = divmod(m, 60)
        extra.append("⏱ " + (f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"))
    tags = " ".join([tag(ch["brand"])] + [tag(e) for e in ch["exams"]])
    return (f"{head} · {html.escape(ch['name'], quote=False)}\n\n<a href=\"{url}\">{html.escape(v['t'], quote=False)}</a>"
            + ("\n" + " · ".join(extra) if extra else "") + f"\n\n{tags}")


# ================= title rules (edit here) =================
# Every upload gets: ex = exams its title is about, fm = format. Both are worked out again on every run,
# so a rule change applies to all 60 days of uploads.

# Channel and brand names that contain an exam name; removed first so they don't count as the topic.
BRANDING = re.compile(
    r"(bpsc\s*(&|and|,|/)\s*jpsc\s*(by\s*)?drishti(\s*ias)?)|(drishti\s*bpsc\s*(&|and|,|/)\s*jpsc)|(drishti\s*(ias\s*)?(uppcs|uppsc|pcs|ras|hcs|mppsc|mpsc|bpsc|haryana))"
    r"|((uppcs|uppsc|bpsc|mppsc|opsc|hcs|haryana|ras|mpsc)\s*(by\s*)?(drishti|study\s*iq)(\s*ias)?)|(study\s*iq\s*(ias|pcs)?)"
    r"|((upsc|bpsc|uppsc|uppcs|mpsc|ras|wbpsc)\s*wallah)|(kgs\s*(bpsc|mppsc))|(pw\s*(uppcs|uppsc|bpsc))|(rasonly)|(bpsc concept wallah)", re.I)

EXAM_RULES = [
    ("UPPCS", r"\bupp(cs|sc)\b|\bup\s*pcs\b|\bro\s*/?\s*aro\b|यूपीपीसीएस|यूपीपीएससी"),
    ("BPSC", r"\bbpsc\b|\baedo\b|बीपीएससी"),
    ("JPSC", r"\bjpsc\b|जेपीएससी"),
    ("RAS", r"\bras\b|\brpsc\b|आरएएस"),
    ("MPPSC", r"\bmp\s*psc\b|\bmppsc\b|एमपीपीएससी"),
    ("MPSC", r"\bmpsc\b|राज्यसेवा|\brajyas[ae]va\b|\bcombined?\s+group\b|\bcombine\s+prelims\b"),
    ("HCS", r"\bhcs\b|\bhpsc\b"),
    ("WBPSC", r"\bwbpsc\b|\bwbcs\b|\bpsc clerkship\b"),
    ("OPSC", r"\bopsc\b|\bocs\b"),
    ("State PCS", r"\bstate\s*(pcs|pscs?)\b|\ball\s*pcs\b|\bukpsc\b"),
    ("UPSC", r"\bupsc\b|\bcse\b|\bias\s*(20\d\d|prelims|mains)\b|यूपीएससी"),
]
EXAM_RULES = [(k, re.compile(p, re.I)) for k, p in EXAM_RULES]
# Only used to choose between the exams of a channel that covers several, when the title names none of them.
STATE_HINT = {"BPSC": r"bihar|patna|बिहार|पटना|bhagalpur|gaya\b|muzaffarpur", "JPSC": r"jharkhand|ranchi|झारखंड|dhanbad", "UPPCS": r"uttar pradesh|\bup\b|lucknow|उत्तर प्रदेश|prayagraj",
              "RAS": r"rajasthan|jaipur|राजस्थान", "MPPSC": r"madhya pradesh|\bmp\b|bhopal|मध्य ?प्रदेश", "HCS": r"haryana|हरियाणा", "MPSC": r"maharashtra|mumbai|महाराष्ट्र"}
STATE_HINT = {k: re.compile(p, re.I) for k, p in STATE_HINT.items()}


def exams_of(title, channel_exams):
    t = BRANDING.sub(" ", title)
    hit = [k for k, r in EXAM_RULES if r.search(t)]
    if "State PCS" in hit and len(hit) > 2:
        hit.remove("State PCS")
    if hit:
        return hit
    if len(channel_exams) > 1:
        local = [e for e in channel_exams if e in STATE_HINT and STATE_HINT[e].search(t)]
        if local:
            return local
    return list(channel_exams)


NEWS_LIVE_MAX = 25 * 60  # a live of 25 minutes or less is a short news stream, not a class


def kind3(v):
    """v = video, n = short news stream, c = class or longer live."""
    if v["k"] != "live":
        return "v"
    secs = v.get("d") or ((NOW - parse(v["as"])).total_seconds() if v.get("as") and v.get("ls") == "live" else 0)
    return "n" if 0 < secs <= NEWS_LIVE_MAX and v.get("ls") != "live" else "c"


# ---- exam updates: an exam name and an exam event in the same part of the title ----
UPDATE_EXAMS = [
    ("BPSC AEDO", r"\baedo\b"), ("UP RO ARO", r"\bro\s*/?\s*aro\b"), ("UPSC EPFO", r"\bepfo\b|\bapfc\b"), ("UPSC CAPF", r"\bcapf\b"), ("UPSC CDS", r"\bcds\b"),
    ("UKPSC", r"\bukpsc\b"), ("UP Police", r"\bup\s*police\b"), ("WBPSC Clerkship", r"\bclerkship\b"),
    ("UPPCS", r"\bupp(cs|sc)\b|\bup\s*pcs\b"), ("BPSC", r"\bbpsc\b|बीपीएससी"), ("JPSC", r"\bjpsc\b"), ("RAS", r"\bras\b"), ("MPPSC", r"\bmp\s*psc\b|\bmppsc\b"),
    ("MPSC", r"\bmpsc\b|राज्यसेवा"), ("HCS", r"\bhcs\b|\bhpsc\b"), ("OPSC", r"\bopsc\b|\bocs\b"), ("WBPSC", r"\bwbpsc\b|\bwbcs\b"), ("UPSC", r"\bupsc\b|\bias (prelims|mains)\b"),
]
UPDATE_EXAMS = [(k, re.compile(p, re.I)) for k, p in UPDATE_EXAMS]
UPDATE_EVENTS = [
    ("paper and cut off", r"answer\s*key|(?<!news)(?<!news )paper\s*(analysis|solution|discussion|review|sol\b)|exam\s*analysis|उत्तर\s*कुंजी|cut\s*-?\s*off|safe\s*score|कट\s*ऑफ"),
    ("result", r"\bresults?\b(?!\s*orient)|merit\s*list|रिजल्ट|निकाल|परीक्षा\s*परिणाम|(exam|prelims?|result|mains)\s*(cancel|रद्द)|re-?exam\b|paper\s*leak"),
    ("admit card", r"admit\s*card|hall\s*ticket|हॉल\s*तिकीट|प्रवेश\s*पत्र"),
    ("notification and form", r"\bnotification\b|अधिसूचना|form\s*fill|apply\s*online|last\s*date|\brecruitment\b|vacanc(y|ies)|भर्ती|जाहिरात"),
    ("exam date", r"exam\s*date|postpone|exam\s*calendar|exam\s*schedule|स्थगित|परीक्षा\s*तिथि|exam\s*kab|कब\s*होगा|new\s*exam\s*pattern|syllabus\s*change"),
]
UPDATE_EVENTS = [(k, re.compile(p, re.I)) for k, p in UPDATE_EVENTS]
NOT_UPDATE = re.compile(r"the\s*hindu|indian\s*express|news\s*paper|editorial|\bpib\b|current\s*affairs|scholarship|\bmock\b|test\s*series|\bpyqs?\b|previous\s*year|model\s*paper|topper|mock\s*interview|\bdemo\b|orientation|complete\s*course|how\s*to\s*clear|target\s*\d|\d+\s*-?\s*years?\b.*cut|answer\s*writing", re.I)


def update_of(title):
    """(exam, event) when the title is about an exam update, else None. 'Newspaper Analysis' never counts."""
    if NOT_UPDATE.search(title):
        return None
    t = BRANDING.sub(" ", title)
    parts = [p for p in re.split(r"\s*[|।]+\s*|\s\|\|\s", t) if p.strip()]
    if not parts:
        return None
    exam_in = lambda p: next((k for k, r in UPDATE_EXAMS if r.search(p)), None)
    lead = exam_in(parts[0])
    for i, p in enumerate(parts):
        ev = next((k for k, r in UPDATE_EVENTS if r.search(p)), None)
        if ev:
            ex = exam_in(p) or (lead if lead != "UPSC" else None)
            if ex:
                return ex, ev
    return None


FORMAT_RULES = [
    ("marathon", r"marathon|one\s*-?\s*shot|crash\s*course|full\s*revision|complete\s*revision|rapid\s*revision|maha\s*revision|मैराथन|\d+\s*(hours?|घंटे)\b"),
    ("news", r"current\s*affairs?|the\s*hindu|indian\s*express|news\s*paper|editorial|\bpib\b|news\s*analysis|daily\s*news|करंट|करेंट|समसामयिक|चालू\s*घ|দৈনিক|କରେଣ୍ଟ"),
    ("mcq", r"\bmcqs?\b|\bpyqs?\b|\bquiz\b|\bquestions?\b|previous\s*year|practice\s*(set|session)|\bset\s*-?\s*\d+|mock|test\s*(series|discussion)|प्रश्न"),
    ("strategy", r"strateg|topper|interview|how\s*to\b|road\s*map|book\s*-?list|study\s*plan|mistakes?|motivat|mentorship|guidance|\bsyllabus\b|\bAIR\b|\brank\b|रणनीति|preparation"),
    ("promo", r"(new|free|live)?\s*batch\s*(launch|start|open)|admission\s*open|launch(ing|ed)?\s*(of|today)|enrol|discount|scholarship|orientation|₹\s*1\b|official\s*trailer"),
    ("class", r"\blec(ture)?s?\b|\bclass(es)?\b|\bchapter\b|\bepisode\b|\bpart\s*-?\s*\d|\bday\s*-?\s*\d|\bunit\b|\bbatch\b|\bncert\b|\bfoundation\b|कक्षा|अध्याय|भाग"),
]
FORMAT_RULES = [(k, re.compile(p, re.I)) for k, p in FORMAT_RULES]


def format_of(v):
    t = v["t"]
    if update_of(t):
        return "update"
    for k, r in FORMAT_RULES:
        if r.search(t):
            return k
    secs = v.get("d") or 0
    return "explainer" if (v["k"] == "video" and secs <= 45 * 60) or 0 < secs <= NEWS_LIVE_MAX else "class"


# ---- exam fit of a news story. Weights (0 to 10) are a syllabus judgement, NOT counted from past papers. ----
FIT = [  # topic, UPSC, PCS, rule
    ("Polity and law", 9, 7, r"constitution|parliament|lok\s*sabha|rajya\s*sabha|\bbills?\b|\bact\b|amendment|supreme\s*court|high\s*court|governor|president'?s?\s*rule|delimitation|reservation|election\s*commission|\bucc\b|civil\s*code|judg(e)?ment|\bcag\b|संविधान|विधेयक|आरक्षण"),
    ("Schemes", 7, 9, r"\byojana\b|\bscheme\b|\bmission\b|\babhiyan\b|\bpm\s*[a-z]+\s*(yojana|setu)|योजना"),
    ("Environment", 9, 8, r"ramsar|tiger|biodivers|wildlife|national\s*park|sanctuary|climate|\bcop\s*\d|pollution|species|wetland|forest|elephant|cheetah|renewable|solar|sustainable|\bsaf\b|green\s*hydrogen|पर्यावरण"),
    ("Economy", 8, 7, r"\bgst\b|\brbi\b|inflation|\bgdp\b|budget|fiscal|\brepo\b|trade\s*deal|\bfta\b|tariff|pay\s*commission|bank|econom|\brupee\b|अर्थव्यवस्था"),
    ("Science and tech", 8, 7, r"\bisro\b|satellite|quantum|semiconductor|nuclear|artificial\s*intelligence|\bai\b|vaccine|virus|telescope|chandrayaan|gaganyaan|biotech|rocket"),
    ("International bodies", 8, 6, r"\bg20\b|\bbrics\b|\bquad\b|\bsco\b|\basean\b|united\s*nations|\bunsc\b|\bwto\b|\bimf\b|world\s*bank|treaty|summit|bilateral"),
    ("Reports and indices", 7, 9, r"\bindex\b|\breport\b|\branking\b|\bsurvey\b|census"),
    ("Culture and heritage", 8, 8, r"unesco|heritage|gi\s*tag|\btemple\b|\bcaves?\b|festival|classical|archaeolog|inscription"),
    ("Geography and disasters", 7, 8, r"cyclone|earthquake|flood|monsoon|river|\bdam\b|canal|tunnel|glacier|volcano|landslide"),
    ("Defence", 6, 7, r"missile|exercise\s|warship|submarine|\bdrdo\b|\bnavy\b|air\s*force|bhargavastra|drone"),
    ("State affairs", 3, 8, r"bihar|uttar\s*pradesh|rajasthan|madhya\s*pradesh|haryana|maharashtra|jharkhand|odisha|panchayat|district|cabinet|बिहार|राजस्थान|हरियाणा|मध्य\s*प्रदेश"),
    ("Infrastructure", 4, 7, r"expressway|railways?|airport|bullet\s*train|corridor|\bmetro\b|\bport\b|highway"),
    ("Immigration and social policy", 5, 4, r"immigration|\bvisa\b|women|education\s*policy|\bnep\b|health"),
]
FIT = [(n, a, b, re.compile(p, re.I)) for n, a, b, p in FIT]
VIEW_BAIT = re.compile(r"\bmodi\b|\btrump\b|\bwar\b|attack|destroy|shock|slams?|warning|\bvs\b|exposed|angry|revenge|humiliat|big\s*blow|pakistan|मोदी|युद्ध", re.I)


def fit_of(text):
    """(topic, UPSC fit, PCS fit), 0 to 10. War, leader and shock framing is marked down."""
    hits = [(a, b, n) for n, a, b, r in FIT if r.search(text)]
    if not hits:
        return "Other", 2, 2
    up, pc = max(h[0] for h in hits), max(h[1] for h in hits)
    topic = max(hits, key=lambda h: h[0] + h[1])[2]
    bait = 3 if VIEW_BAIT.search(text) else 0
    return topic, max(0, up - bait), max(0, pc - bait)


# ---- same story from different channels ----
WORD = re.compile(r"[a-z0-9\u0900-\u097f\u0980-\u09ff\u0b00-\u0b7f]+")
STOPW = set("the a an and or of in on for to by with is are was be will has have what why how who when which vs from at as its it this that your you all new big full explained explain analysis know about after "
            "can could should does do did india indian indias upsc ias ips cse pcs prelims mains exam exams gs gs1 gs2 gs3 gs4 paper current affairs news daily today live important complete latest update study iq studyiq drishti pw "
            "onlyias only wallah unacademy vision nextias next sanskriti rwa edu teria sir maam mam dr hindi english bpsc uppcs uppsc ras mppsc mpsc hcs hpsc jpsc opsc wbpsc state psc 2024 2025 2026 2027 2028 "
            "ankit agrawal details detail facts must watch topic video explainer under into over out up now more most get gets key major first की का के में है और से को पर क्या क्यों कैसे ने भारत पहली पहला स्वदेशी मिली मिला बड़ा नया नई".split())


def words_of(title):
    t = BRANDING.sub(" ", title.replace("’", "'").lower()).replace("'s", "")
    parts = [p for p in re.split(r"[|।]", t) if p.strip()]
    lead = " ".join(parts[:2]) if parts and len(WORD.findall(parts[0])) < 5 else (parts[0] if parts else "")
    out = []
    for w in WORD.findall(lead):
        if w in STOPW or (len(w) < 3 and not w.isdigit()) or re.fullmatch(r"20\d\d|\d", w):
            continue
        out.append(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w)
    return set(out)


STORY_WINDOW = timedelta(days=4)
UPDATE_WINDOW = timedelta(hours=72)


def build_stories(videos, by_cid):
    """Fixed pipeline: tag, group, score. Returns {updates, news} with the newest and widest stories first."""
    aired = [v for v in videos.values() if v.get("ls") != "upcoming" and v["c"] in by_cid]
    brand = lambda v: by_cid[v["c"]]["brand"]
    row = lambda vs: {"ids": [v["id"] for v in sorted(vs, key=lambda v: -(v.get("v") or 0))][:12], "n": len(vs), "views": sum(v.get("v") or 0 for v in vs),
                      "brands": sorted({brand(v) for v in vs if brand(v) != HOME}), "home": [v["id"] for v in vs if brand(v) == HOME],
                      "first": min(air_time(v) for v in vs), "last": max(air_time(v) for v in vs)}
    # 1) exam updates: grouped by exam and event
    groups = {}
    for v in aired:
        if age(v) <= UPDATE_WINDOW:
            u = update_of(v["t"])
            if u:
                groups.setdefault(u, []).append(v)
    # our side is checked over 14 days (30 for papers and cut offs), so an update we covered early is not called missed
    ours_up = {}
    for v in aired:
        if brand(v) == HOME and age(v) <= timedelta(days=30):
            u = update_of(v["t"])
            if u and (u[1] == "paper and cut off" or age(v) <= timedelta(days=14)):
                ours_up.setdefault(u, []).append(v["id"])
    updates = [dict(key=f"{e}|{ev}", exam=e, event=ev, **dict(row(vs), home=ours_up.get((e, ev), []))) for (e, ev), vs in groups.items()]
    updates.sort(key=lambda s: (-len(s["brands"]), -s["views"]))
    # 2) news stories: grouped by the rare words their titles share
    pool = [(v, words_of(v["t"])) for v in aired if age(v) <= timedelta(days=30) and v.get("fm") in ("explainer", "news", "update")]
    df = {}
    for _, w in pool:
        for x in w:
            df[x] = df.get(x, 0) + 1
    idf = {x: math.log((len(pool) + 1) / c) for x, c in df.items()}
    docs = [(v, w) for v, w in pool if age(v) <= STORY_WINDOW and v["fm"] == "explainer" and len(w) >= 2]
    docs.sort(key=lambda d: -(d[0].get("v") or 0))
    wt = lambda w: sum(idf.get(x, 6) for x in w)
    clusters = []
    for v, w in docs:
        best, score = None, 0
        for c in clusters:
            sims = []
            for _, cw in c:
                both = w & cw
                rare = [x for x in both if idf[x] > 3.5]
                sims.append(2 * wt(both) / (wt(w) + wt(cw)) if len(both) >= 2 and rare else 0)
            s = sum(sims) / len(sims)
            if s > score:
                best, score = c, s
        if best is not None and score >= 0.27:
            best.append((v, w))
        else:
            clusters.append([(v, w)])
    ours = [(v, w) for v, w in ((v, words_of(v["t"])) for v in videos.values() if v["c"] in by_cid and brand(v) == HOME and age(v) <= timedelta(days=7)) if w]
    news = []
    for c in clusters:
        vs = [v for v, _ in c]
        r = row(vs)
        if len(r["brands"]) < 2:
            continue
        # looser check on our side, over 7 days and every format, so a story we did cover is not called missed
        near = lambda a, b: len(a & b) >= 2 and any(idf.get(x, 9) > 3.5 for x in a & b) and 2 * wt(a & b) / (wt(a) + wt(b)) >= 0.22
        r["home"] = sorted(set(r["home"]) | {v["id"] for v, w in ours if any(near(w, cw) for _, cw in c)})
        topic, up, pc = fit_of(" ".join(v["t"] for v in vs[:4]))
        news.append(dict(title=re.split(r"\s*\|", vs[0]["t"])[0].strip()[:110], topic=topic, upsc=up, pcs=pc, **r))
    news.sort(key=lambda s: (-len(s["brands"]), -s["views"]))
    return {"updated": NOW_ISO, "updates": updates[:40], "news": news[:80]}


def missed_updates(stories):
    """Exam updates that 2 or more brands covered and the home brand did not."""
    return [s for s in stories["updates"] if len(s["brands"]) >= 2 and not s["home"] and NOW - parse(s["last"]) <= timedelta(hours=24)]


# ---- which IST day do new views belong to? ----
# Viewing by hour of day (IST), smoothed from the tracker's own 17 to 19 Dec 2026 readings, when it ran often.
HOUR_W = [.8, .55, .4, .25, .15, .15, .2, .35, .6, .8, 1, 1, 1.2, 1.2, 1.05, 1.05, 1.2, 1.1, 1.1, 1.3, 1.5, 1.5, 1.4, 1.2]


def spread(delta, start, end):
    """Split views gained between two readings across the IST days in between. {day: views}, adds up to delta."""
    if delta <= 0:
        return {}
    start = min(start, end)
    if ist_day(start) == ist_day(end):
        return {ist_day(end): delta}
    w, t = {}, start.astimezone(IST)
    stop = end.astimezone(IST)
    while t < stop:
        nxt = min(stop, t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        d = t.strftime("%Y-%m-%d")
        w[d] = w.get(d, 0) + HOUR_W[t.hour] * (nxt - t).total_seconds()
        t = nxt
    total, days, out, used = sum(w.values()), sorted(w), {}, 0
    for d in days[:-1]:
        out[d] = int(delta * w[d] / total); used += out[d]
    out[days[-1]] = delta - used
    return {d: x for d, x in out.items() if x}


# ---------------- main ----------------
def main():
    args = set(sys.argv[1:])
    if "--chat-id" in args:
        res = tg("getUpdates", {})
        chats = {(u.get("message") or {}).get("chat", {}).get("id"): (u.get("message") or {}).get("chat", {}).get("first_name") for u in res.get("result", [])}
        chats.pop(None, None)
        print(chats or "No messages yet. Open your bot in Telegram, press Start, send 'hi', then run this again.")
        return
    if "--test" in args:
        tg("sendMessage", {"chat_id": CHAT, "text": "✅ Test message from your YouTube tracker."})
        print("Test message sent.")
        return
    dry = "--dry-run" in args

    channels = load_channels()
    by_cid = {c["id"]: c for c in channels}
    old_channels = {c["id"]: c for c in load("channels.json", {"channels": []})["channels"]}
    videos = {v["id"]: v for v in load("videos.json", {"videos": []})["videos"]}
    details = load("details.json", {})
    history = load("history.json", {})
    daily = load("daily.json", {"days": {}})
    alerts = load("alerts.json", None)
    first_alert_run = alerts is None
    alerts = alerts or {"sent": {}, "pending": {}}
    meta = load("meta.json", {})
    split = load("split.json", {"since": None, "days": {}})
    prev_views = {k: v["v"] for k, v in videos.items() if "v" in v}
    prev_read = {k: parse(v["u"]) for k, v in videos.items() if v.get("u")}
    refreshed = set()

    # 1) discovery from RSS (free) -- the type comes only from the playlist, so premieres stay "video"
    def fetch(c):
        return c["id"], rss("UULF" + c["id"][2:]), rss("UULV" + c["id"][2:])

    with cf.ThreadPoolExecutor(8) as ex:
        feeds = list(ex.map(fetch, channels))
    in_rss = set()
    for cid, vids, lives in feeds:
        for kind, items in (("video", vids), ("live", lives)):
            for it in items:
                v = videos.setdefault(it["id"], {"id": it["id"], "c": cid, "k": kind, "t": it["t"], "p": it["p"]})
                in_rss.add(it["id"])
                if not KEY:
                    v.update(t=it["t"], v=it["v"], l=it["l"], u=NOW_ISO)
                    refreshed.add(it["id"])

    if KEY:
        # 2) daily backfill so the last 60 days are complete (items found here are never alerted)
        last = parse(meta.get("backfill"))
        if not last or NOW - last > timedelta(hours=20):
            for c in channels:
                for kind, prefix in (("video", "UULF"), ("live", "UULV")):
                    token, pages = None, 0
                    while pages < 4:
                        params = {"part": "contentDetails,snippet", "playlistId": prefix + c["id"][2:], "maxResults": 50}
                        if token:
                            params["pageToken"] = token
                        try:
                            res = api("playlistItems", **params)
                        except NotFound:
                            break  # channel has no uploads of this type
                        except RuntimeError as e:
                            print("backfill:", e); break
                        pages += 1
                        stop = False
                        for it in res.get("items", []):
                            vid = it["contentDetails"]["videoId"]
                            pub = it["contentDetails"].get("videoPublishedAt") or it["snippet"]["publishedAt"]
                            if NOW - parse(pub) > RETAIN:
                                stop = True; continue
                            videos.setdefault(vid, {"id": vid, "c": c["id"], "k": kind, "t": it["snippet"]["title"], "p": pub})
                        token = res.get("nextPageToken")
                        if stop or not token:
                            break
            meta["backfill"] = NOW_ISO

        # 3) refresh stats: <3 days every run, 3-14 days every 6h, older once a day; live/upcoming every run
        due = []
        for v in videos.values():
            a = age(v)
            stale = NOW - (parse(v.get("u")) or datetime(2000, 1, 1, tzinfo=timezone.utc))
            every = timedelta(0) if a < timedelta(days=3) else timedelta(hours=6) if a < timedelta(days=14) else timedelta(hours=24)
            if v.get("ls") in ("live", "upcoming") or "v" not in v or stale >= every - timedelta(minutes=5):
                due.append(v["id"])
        for i in range(0, len(due), 50):
            batch = due[i:i + 50]
            try:
                res = api("videos", part="snippet,statistics,contentDetails,liveStreamingDetails", id=",".join(batch), maxResults=50)
            except RuntimeError as e:
                print("stats:", e); break
            got = set()
            for it in res.get("items", []):
                v = videos[it["id"]]; got.add(it["id"]); refreshed.add(it["id"])
                sn, st, cd, lsd = it["snippet"], it.get("statistics", {}), it.get("contentDetails", {}), it.get("liveStreamingDetails")
                v.update(t=sn["title"], p=sn["publishedAt"], v=int(st.get("viewCount", 0)), l=int(st.get("likeCount", 0)),
                         cm=int(st.get("commentCount", 0)), d=duration(cd.get("duration")), u=NOW_ISO)
                details[it["id"]] = {"tg": (sn.get("tags") or [])[:12], "ds": (sn.get("description") or "")[:400]}
                if lsd:  # live stream or premiere: timing only, the type stays as discovered
                    v["ss"], v["as"], v["ae"] = lsd.get("scheduledStartTime"), lsd.get("actualStartTime"), lsd.get("actualEndTime")
                    v["ls"] = "ended" if v["ae"] else "live" if v["as"] else "upcoming"
                    if "concurrentViewers" in lsd:
                        v["cv"] = int(lsd["concurrentViewers"]); v["pv"] = max(v.get("pv", 0), v["cv"])
                    elif v["ls"] != "live":
                        v.pop("cv", None)
            for vid in batch:
                if vid not in got:  # deleted or made private
                    videos.pop(vid, None); details.pop(vid, None)

        # 4) channel stats
        ids = [c["id"] for c in channels]
        for i in range(0, len(ids), 50):
            try:
                res = api("channels", part="snippet,statistics", id=",".join(ids[i:i + 50]), maxResults=50)
            except RuntimeError as e:
                print("channels:", e); break
            for it in res.get("items", []):
                c = by_cid[it["id"]]; st = it["statistics"]
                c.update(subs=int(st.get("subscriberCount", 0)), views=int(st.get("viewCount", 0)), count=int(st.get("videoCount", 0)),
                         thumb=it["snippet"]["thumbnails"].get("default", {}).get("url"), handle=it["snippet"].get("customUrl"))

    today = ist_day(NOW)
    yesterday = ist_day(NOW - timedelta(days=1))
    for c in channels:
        o = old_channels.get(c["id"], {})
        for k in ("subs", "views", "count", "thumb", "handle"):
            c.setdefault(k, o.get(k))
        hist = [h for h in o.get("hist", []) if h[0] != today]
        if c.get("subs") is not None:
            hist.append([today, c["subs"], c.get("views"), c.get("count")])
        c["hist"] = hist[-120:]

    # 5) views gained per channel per IST day, views at 24h, history and 6h growth
    daily["days"].setdefault(today, {})
    split["since"] = split["since"] or ist_day(NOW + timedelta(days=1))  # first full day of exam and type totals
    now_min = int(NOW.timestamp() // 60)
    new_hist = {}
    for vid, v in list(videos.items()):
        if age(v) > RETAIN or v["c"] not in by_cid:
            videos.pop(vid); details.pop(vid, None); continue
        if "v" not in v:
            continue
        if vid in refreshed:
            old, read = prev_views.get(vid), prev_read.get(vid)
            if old is not None:
                parts = spread(max(0, v["v"] - old), read or NOW, NOW)
            elif age(v) <= timedelta(hours=48) and v["c"] in old_channels:
                parts = spread(v["v"], parse(air_time(v)), NOW)  # new upload: its views came in since it aired
            else:
                parts = {}                                        # older upload seen for the first time: sets a baseline
            v["ex"], v["fm"] = exams_of(v["t"], by_cid[v["c"]]["exams"]), format_of(v)
            k3 = "vnc".index(kind3(v))
            for d, x in parts.items():
                b = daily["days"].setdefault(d, {}).setdefault(v["c"], [0, 0]); b[0 if v["k"] == "video" else 1] += x
                for e in v["ex"]:                                 # a title naming two exams counts half in each
                    sp = split["days"].setdefault(d, {}).setdefault(v["c"], {}).setdefault(e, [0, 0, 0])
                    sp[k3] = round(sp[k3] + x / len(v["ex"]), 1)
            # per-upload views gained: gt = today (IST), gy = yesterday, gd = the day gt belongs to
            if v.get("gd") != today:
                v["gy"] = v.get("gt", 0) if v.get("gd") == yesterday else 0
                v["gt"], v["gd"] = 0, today
            v["gt"] += parts.get(today, 0); v["gy"] = v.get("gy", 0) + parts.get(yesterday, 0)
            # views at exactly 24h: read between the last reading before and the first reading after
            if "v24" not in v and age(v) >= timedelta(hours=24) and v.get("ls") != "upcoming":
                mark = parse(air_time(v)) + timedelta(hours=24)
                if old is not None and read and read < mark and NOW - read <= timedelta(hours=14):
                    v["v24"] = round(old + (v["v"] - old) * (mark - read).total_seconds() / max(1, (NOW - read).total_seconds()))
                elif age(v) <= timedelta(hours=26):
                    v["v24"] = v["v"]
        else:
            v["ex"], v["fm"] = exams_of(v["t"], by_cid[v["c"]]["exams"]), format_of(v)
        a = age(v)
        if a > HIST_KEEP or v.get("ls") == "upcoming":
            v.pop("g6", None); continue
        h = history.get(vid, [])
        gap = 55 if a < timedelta(hours=48) else 355
        if h and now_min - h[-1][0] < gap:
            h[-1] = [now_min, v["v"]] if v.get("ls") == "live" else h[-1]
        else:
            h.append([now_min, v["v"]])
        new_hist[vid] = h[-80:]
        past = [s for s in h if s[0] <= now_min - 360]
        if past:
            s = past[-1]; v["g6"] = round((v["v"] - s[1]) / max(1, (now_min - s[0]) / 60))
        else:
            v["g6"] = round(v["v"] / max(1, a.total_seconds() / 3600))
    for k in sorted(daily["days"])[:-DAILY_KEEP]:
        daily["days"].pop(k)
    for k in sorted(split["days"])[:-DAILY_KEEP]:
        split["days"].pop(k)
    # how often the tracker ran each IST day, so the page can warn about thin days
    runs = meta.get("runs")
    if runs is None:
        runs = {}
        for t in {s[0] for h in history.values() for s in h}:
            d = ist_day(datetime.fromtimestamp(t * 60, timezone.utc)); runs[d] = runs.get(d, 0) + 1
        runs.pop(min(runs), None) if runs else None  # the oldest day is cut off by the 7 day history
    runs[today] = runs.get(today, 0) + 1
    meta["runs"] = {d: runs[d] for d in sorted(runs)[-DAILY_KEEP:]}
    for vid in [k for k in details if k not in videos]:
        details.pop(vid)

    # 6) Telegram alerts
    can_send = bool(TOKEN and CHAT) or dry
    sent, pending = alerts["sent"], alerts["pending"]
    outbox = []
    for vid in in_rss:
        v = videos.get(vid)
        if not v or vid in sent:
            continue
        sent[vid] = NOW_ISO
        # a channel just added to channels.csv: record its existing uploads silently instead of flooding Telegram
        newly_added = bool(old_channels) and v["c"] not in old_channels
        if first_alert_run or newly_added or (NOW - parse(v["p"]) > ALERT_MAX_AGE and age(v) > ALERT_MAX_AGE):
            continue
        if not KEY and v["k"] == "live":
            st, ss = scrape_live(vid)
            if st: v["ls"] = st
            if ss: v["ss"] = iso(ss)
        ls = v.get("ls")
        if ls == "upcoming":
            pending[vid] = NOW_ISO; outbox.append(("upcoming", v))
        elif ls == "live":
            outbox.append(("live", v))
        elif v["k"] == "live" and ls == "ended":
            continue  # a stream that already finished before we saw it
        else:
            outbox.append(("stream" if v["k"] == "live" else "video", v))
    queued = {v["id"] for _, v in outbox}
    for vid, first in list(pending.items()):
        v = videos.get(vid)
        if not v or NOW - parse(first) > UPCOMING_TTL:
            pending.pop(vid); continue
        if vid in queued:
            continue
        if not KEY:
            st, _ = scrape_live(vid)
            if st: v["ls"] = st
        if v.get("ls") == "live":
            outbox.append(("live", v)); pending.pop(vid)
        elif v.get("ls") == "ended":
            pending.pop(vid)
    for vid in [k for k, t in sent.items() if NOW - parse(t) > timedelta(days=14)]:
        sent.pop(vid)

    # breakouts: uploads 3-36h old running well ahead of their channel's usual views at 24h
    usual = {}
    for v in videos.values():
        if v.get("v24") is not None:
            usual.setdefault((v["c"], v["k"]), []).append(v["v24"])
    usual = {k: sorted(l)[len(l) // 2] for k, l in usual.items() if len(l) >= 5}
    seed_breakouts = "breakouts" not in alerts  # first run with this feature: record, don't alert
    broke = alerts.setdefault("breakouts", {})
    found = []
    for v in videos.values():
        a = age(v)
        if v["id"] in broke or v.get("ls") in ("upcoming", "live") or not timedelta(hours=3) <= a <= timedelta(hours=36):
            continue
        m = usual.get((v["c"], v["k"]))
        if not m or m < 300:
            continue
        expected = max(100, m * min(1.0, (a.total_seconds() / 86400) ** 0.5))  # views are front-loaded, so scale by sqrt of age
        ratio = v.get("v", 0) / expected
        if ratio >= 5 and v.get("v", 0) >= 2000:
            found.append(dict(v, _ratio=ratio))
    for v in sorted(found, key=lambda x: -x["_ratio"])[:len(found) if seed_breakouts else 3]:
        broke[v["id"]] = NOW_ISO
        if not first_alert_run and not seed_breakouts:
            outbox.append(("breakout", v))
    for vid in [k for k, t in broke.items() if NOW - parse(t) > timedelta(days=14)]:
        broke.pop(vid)

    # exam updates: 2 or more brands covered it, the home brand has not. One alert per exam and event.
    stories = build_stories(videos, by_cid)
    seed_updates = "updates" not in alerts  # first run with this feature: record, don't alert
    told = alerts.setdefault("updates", {})
    fresh = [s for s in missed_updates(stories) if s["key"] not in told]
    for s in fresh[:len(fresh) if seed_updates else 3]:
        told[s["key"]] = NOW_ISO
        if not first_alert_run and not seed_updates:
            outbox.append(("update", dict(videos[s["ids"][0]], _story=s)))
    active = {s["key"] for s in stories["updates"]}
    for k in [k for k, t in told.items() if k not in active and NOW - parse(t) > timedelta(days=5)]:
        told.pop(k)

    # evening summary, once a day after 9 PM IST
    summary = None
    if NOW.astimezone(IST).hour >= 21 and alerts.get("summary_day") != today and not first_alert_run:
        alerts["summary_day"] = today
        summary = build_summary(videos, by_cid, daily["days"].get(today, {}), today)

    outbox.sort(key=lambda o: air_time(o[1]))
    print(f"Checked {len(channels)} channels. Uploads tracked: {len(videos)}. Alerts: {len(outbox)}"
          + (" [first run: recording existing uploads, no alerts]" if first_alert_run else ""))
    if can_send:
        try:
            for kind, v in outbox:
                cap = caption(kind, v, by_cid[v["c"]])
                if dry:
                    print("---\n" + re.sub(r"<[^>]+>", "", cap)); continue
                tg("sendPhoto", {"chat_id": CHAT, "photo": f"https://i.ytimg.com/vi/{v['id']}/hqdefault.jpg", "caption": cap, "parse_mode": "HTML"})
                time.sleep(1.1)
            if summary:
                if dry:
                    print("--- SUMMARY\n" + re.sub(r"<[^>]+>", "", summary))
                else:
                    tg("sendMessage", {"chat_id": CHAT, "parse_mode": "HTML", "text": summary, "disable_web_page_preview": "true"})
            if first_alert_run and not dry:
                tg("sendMessage", {"chat_id": CHAT, "parse_mode": "HTML",
                                   "text": f"✅ <b>Tracker is on.</b> Watching {len(channels)} channels for new videos and live streams (no Shorts)."})
        except RuntimeError as e:
            print("telegram:", e)

    # 7) save
    lean = ("id", "c", "k", "t", "p", "ss", "as", "ae", "ls", "d", "v", "l", "cm", "cv", "pv", "u", "v24", "g6", "gt", "gy", "gd", "ex", "fm")
    out = [{k: v[k] for k in lean if v.get(k) is not None} for v in sorted(videos.values(), key=air_time, reverse=True)]
    qday = NOW.astimezone(timezone(timedelta(hours=-8))).strftime("%Y-%m-%d")  # API quota resets at Pacific midnight
    if meta.get("quota_day") != qday:
        meta["quota_day"], meta["quota_used"] = qday, 0
    meta["quota_used"] = meta.get("quota_used", 0) + quota
    meta.update(updated=NOW_ISO, api=bool(KEY), videos=len(out), gains_since=meta.get("gains_since") or today,
                vgains_since=meta.get("vgains_since") or today)  # first (partial) day of per-upload gains
    save("channels.json", {"channels": channels})
    save("videos.json", {"videos": out})
    save("daily.json", daily)
    save("split.json", split)
    save("stories.json", stories)
    save("details.json", details)
    save("history.json", new_hist)
    save("alerts.json", alerts)
    save("meta.json", meta)
    print(f"API units this run: {quota} (today {meta['quota_used']}).")


if __name__ == "__main__":
    main()
