#!/usr/bin/env python3
"""Wohnungsmonitor Wien: mehrere Portale -> Filter -> Telegram.

Quellen: willhaben, ImmoScout24, weekend.at, derStandard Immobilien, wohnnet,
immowelt.at, ohne-makler.net (Quellen mit verified=False sind noch ungetestet).

Befehle:
  python monitor.py --check            Jede Quelle einmal testen, HTML nach ./debug/ speichern
  python monitor.py --dry-run          Normaler Lauf, aber nichts senden/speichern
  python monitor.py                    Ein Lauf (fuer cron / GitHub Actions)
  python monitor.py --loop 600         Dauerbetrieb, alle ~10 Minuten
  python monitor.py --get-chat-id      Telegram-Chat-ID anzeigen (nachdem du dem Bot geschrieben hast)
  python monitor.py --test-telegram    Testnachricht senden
Umgebungsvariablen: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import argparse, json, math, os, random, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------------- Kriterien ----------------
MAX_PRICE_IDEAL = 500          # Gesamtmiete inkl. BK, ohne Strom/Gas
MAX_PRICE_HARD = 550
MIN_AREA = 30                  # m2
MAX_ROOMS = 2
HOME_ADDRESS = "Grundsteingasse 29, 1160 Wien"
STUDIO_ADDRESS = "Felberstraße 24, 1150 Wien"
TOP_RADIUS_KM = 1.2            # so nah an der Linie Wohnung <-> Studio = "Top-Lage"
MAX_RADIUS_KM = 6.0
EXCLUDE = re.compile(r"genossenschaft|gemeindewohnung|wiener wohnen|kaufpreis|eigentumswohnung|"
                     r"zu kaufen|wohnung kaufen|anlageobjekt|"
                     r"wg-zimmer|wg zimmer|wohngemeinschaft|mitbewohner|zimmer in (?:einer )?wg|"
                     r"zimmer zu vermieten|zimmer zur (?:unter)?miete|möbliertes zimmer|zimmer in (?:einer |der )?wohnung|"
                     r"gemeinsame[rs]? (?:küche|bad)|\bwg\b(?!-?\s*geeignet)", re.I)
# raus: einzelne Zimmer in Wohnungen mit anderen (WG). Bleibt: ganze Wohnungen, auch 'WG-geeignet'.
PAGES_PER_DISTRICT = 1         # Seite 1 = neueste Inserate (sofern das Portal so sortiert)
DELAY = 1.5                    # Sekunden zwischen Requests pro Portal, nicht verkleinern
EMPTY_RUNS_BEFORE_WARNING = 3

POSTCODES = ["1010", "1020", "1030", "1040", "1050", "1060", "1070", "1080", "1090",
             "1150", "1160", "1170", "1180"]
CENTROIDS = {
    "1010": (48.2082, 16.3738), "1020": (48.2165, 16.4000), "1030": (48.1980, 16.3900),
    "1040": (48.1950, 16.3700), "1050": (48.1870, 16.3560), "1060": (48.1950, 16.3480),
    "1070": (48.2020, 16.3540), "1080": (48.2105, 16.3500), "1090": (48.2230, 16.3590),
    "1150": (48.1960, 16.3270), "1160": (48.2130, 16.3070), "1170": (48.2290, 16.3200),
    "1180": (48.2330, 16.3330),
}
FALLBACK_POINTS = {HOME_ADDRESS: (48.2100, 16.3240), STUDIO_ADDRESS: (48.1985, 16.3350)}

# ---------------- Quellen ----------------
NAMES = {"1010": "innere-stadt", "1020": "leopoldstadt", "1030": "landstrasse", "1040": "wieden",
         "1050": "margareten", "1060": "mariahilf", "1070": "neubau", "1080": "josefstadt",
         "1090": "alsergrund", "1150": "rudolfsheim-fuenfhaus", "1160": "ottakring",
         "1170": "hernals", "1180": "waehring"}
BEZ = {pc: int(pc[1:3]) for pc in POSTCODES}


def pg(n, tmpl):  # Seitenanhang nur ab Seite 2
    return tmpl.format(n=n) if n > 1 else ""


SOURCES = [
    {"name": "willhaben", "key": "", "kind": "willhaben", "verified": False,
     "base": "https://www.willhaben.at",
     "url": lambda pc, n: f"https://www.willhaben.at/iad/immobilien/mietwohnungen/wien/wien-{pc}-{NAMES[pc]}" + pg(n, "?page={n}"),
     "link_re": r"/iad/immobilien/d/[^?#]*?-(\d{6,})/?"},
    {"name": "ImmoScout24", "key": "s24", "kind": "generic", "verified": True,
     "base": "https://www.immobilienscout24.at",
     "url": lambda pc, n: f"https://www.immobilienscout24.at/regional/wien/wien/{BEZ[pc]}-bezirk-{NAMES[pc]}/wohnung-mieten" + pg(n, "/seite-{n}"),
     "link_re": r"/expose/([0-9a-f]{8,})"},
    {"name": "weekend.at", "key": "wk", "kind": "generic", "verified": True,
     "base": "https://www.weekend.at",
     "url": lambda pc, n: f"https://www.weekend.at/de/lp-2002/wohnung-miete-{pc}-wien?p={n}",
     "link_re": r"/de/immobilie/[^/?#]+/([A-Za-z0-9]{10,})"},
    {"name": "derStandard", "key": "ds", "kind": "generic", "verified": False,
     "base": "https://immobilien.derstandard.at",
     "url": lambda pc, n: f"https://immobilien.derstandard.at/suche/wien-{pc}/mieten-wohnung" + pg(n, "?page={n}"),
     "link_re": r"/detail/(\d+)"},
    {"name": "wohnnet", "key": "wn", "kind": "generic", "verified": False,
     "base": "https://www.wohnnet.at",
     "url": lambda pc, n: f"https://www.wohnnet.at/immobilien/mietwohnungen/wien-{pc}-{NAMES[pc]}" + pg(n, "?seite={n}"),
     "link_re": r"/immobilien/[^/?#]*wohnung[^/?#]*?-(\d{6,})"},
    {"name": "immowelt", "key": "iw", "kind": "generic", "verified": False,
     "base": "https://www.immowelt.at",
     "url": lambda pc, n: f"https://www.immowelt.at/suche/wien-{pc}/wohnungen/mieten" + pg(n, "?page={n}"),
     "link_re": r"/expose/([a-z0-9]{6,})"},
    {"name": "ohne-makler", "key": "om", "kind": "generic", "verified": False,
     "base": "https://www.ohne-makler.net",
     "url": lambda pc, n: f"https://www.ohne-makler.net/immobilie/wohnung-mieten/wien-{pc}/" + pg(n, "?page={n}"),
     "link_re": r"/immobilie/(\d{4,})"},
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept-Language": "de-AT,de;q=0.9",
}
HERE = Path(__file__).parent
SEEN_FILE, GEO_FILE, HEALTH_FILE = HERE / "seen.json", HERE / "geo.json", HERE / "health.json"
DRY = False


def load(path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


# ---------------- Geo ----------------
def geocode(address):
    cache = load(GEO_FILE)
    if address in cache:
        return tuple(cache[address])
    try:
        r = requests.get("https://nominatim.openstreetmap.org/search",
                         params={"q": address, "format": "json", "limit": 1},
                         headers={"User-Agent": "wohnungsmonitor-privat/1.0"}, timeout=20)
        res = r.json()
        if res:
            pt = (float(res[0]["lat"]), float(res[0]["lon"]))
            cache[address] = pt
            GEO_FILE.write_text(json.dumps(cache))
            return pt
    except Exception as e:
        print(f"[geo] {address}: {e}", file=sys.stderr)
    return FALLBACK_POINTS[address]


def to_xy(p):
    return (p[1] * 111.32 * math.cos(math.radians(48.2)), p[0] * 110.57)


def dist_to_segment_km(p, a, b):
    px, py = to_xy(p); ax, ay = to_xy(a); bx, by = to_xy(b)
    dx, dy = bx - ax, by - ay
    t = 0 if dx == dy == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


# ---------------- Parsing ----------------
def num(s):
    if s is None:
        return None
    m = re.search(r"\d[\d.]*(?:,\d+)?", str(s))
    if not m:
        return None
    t = m.group(0)
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


N = r"(\d[\d.]*(?:,\d+)?)(?![\d.,])"


def price_of(t):
    for pat in (r"€\s*" + N + r"\s*(?:Brutto|Gesamt|Warm)", r"(?:Brutto|Gesamt|Warm)\w*\s*:?\s*€?\s*" + N,
                N + r"\s*€(?!\s*/)", r"€\s*" + N + r"(?!\s*/)"):
        m = re.search(pat, t, re.I)
        if m:
            return num(m.group(1))
    return None


def area_of(t):
    m = re.search(N + r"\s*m\s*(?:²|2)(?!\d)", t)
    return num(m.group(1)) if m else None


def rooms_of(t):
    m = re.search(N + r"\s*(?:Zi\b|Zimmer)", t, re.I) or re.search(r"Zimmer\s*:?\s*" + N, t, re.I)
    return num(m.group(1)) if m else None


def clean(s):
    return re.sub(r"\s+", " ", unescape(s)).strip()


def card_text(a):
    node = a
    for _ in range(6):
        t = clean(node.get_text(" "))
        if "€" in t and re.search(r"m\s*(?:²|2)(?!\d)", t) and len(t) < 1500:
            return t
        node = node.parent
        if node is None or node.name in ("body", "html"):
            break
    return None


def parse_generic(src, html, pc):
    """Struktur-unabhaengig: Links auf Inserate + naechster Container mit Preis und m²."""
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    for a in soup.find_all("a", href=True):
        m = re.search(src["link_re"], a["href"])
        if not m:
            continue
        text = card_text(a)
        if not text:
            continue
        iid = f"{src['key']}:{m.group(1) if m.groups() else m.group(0)}"
        title = clean(a.get("title") or a.get_text(" "))
        rest = title if len(title) > 15 else text[:140]
        old = out.get(iid)
        if old and len(old["title"]) >= len(rest):
            continue
        pcm = re.search(r"\b(1[012]\d0)\b", text)
        out[iid] = {"source": src["name"], "id": iid, "title": rest[:140], "text": text.lower(),
                    "price": price_of(text), "area": area_of(text), "rooms": rooms_of(text),
                    "postcode": pc or (pcm.group(1) if pcm else None), "location": "", "point": None,
                    "url": urljoin(src["base"], a["href"].split("#")[0])}
    return out


def parse_willhaben(src, html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("kein __NEXT_DATA__")
    ads = json.loads(m.group(1))["props"]["pageProps"]["searchResult"]["advertSummaryList"]["advertSummary"]
    out = {}
    for ad in ads:
        a = {x["name"]: (x.get("values") or [None])[0] for x in ad["attributes"]["attribute"]}
        pt = None
        if a.get("COORDINATES") and "," in a["COORDINATES"]:
            try:
                pt = tuple(float(v) for v in a["COORDINATES"].split(",")[:2])
            except ValueError:
                pass
        title = ad.get("description", "")
        out[str(ad["id"])] = {
            "source": "willhaben", "id": str(ad["id"]), "title": title, "text": title.lower(),
            "price": num(a.get("RENT/PER_MONTH_LETTINGS") or a.get("PRICE")),
            "area": num(a.get("ESTATE_SIZE/LIVING_AREA")), "rooms": num(a.get("NUMBER_OF_ROOMS")),
            "postcode": a.get("POSTCODE"), "location": a.get("LOCATION", ""), "point": pt,
            "url": src["base"] + "/iad/" + a["SEO_URL"] if a.get("SEO_URL") else None}
    return out


def parse_page(src, html, pc):
    if src["kind"] == "willhaben":
        try:
            return parse_willhaben(src, html)
        except Exception as e:
            print(f"[willhaben] JSON-Parser: {e}, nutze generischen Parser", file=sys.stderr)
    return parse_generic(src, html, pc)


# ---------------- Abruf ----------------
SESSION = requests.Session()


def fetch(url):
    r = SESSION.get(url, headers=HEADERS, timeout=25)
    if r.status_code in (403, 429):
        raise RuntimeError(f"HTTP {r.status_code}: Portal blockt/limitiert uns")
    r.raise_for_status()
    return r.text


def collect_source(src, pcs=None, pages=PAGES_PER_DISTRICT, dump=None):
    items, errors = {}, []
    for pc in pcs or POSTCODES:
        for n in range(1, pages + 1):
            url = src["url"](pc, n)
            try:
                html = fetch(url)
            except RuntimeError as e:
                return items, errors + [str(e)]
            except Exception as e:
                errors.append(f"{pc} Seite {n}: {e}")
                break
            finally:
                time.sleep(DELAY)
            if dump:
                dump.mkdir(exist_ok=True)
                (dump / f"{src['name']}_{pc}_{n}.html").write_text(html)
            found = parse_page(src, html, pc)
            if not found:
                errors.append(f"{pc} Seite {n}: keine Inserate erkannt")
                break
            items.update(found)
    return items, errors


# ---------------- Filter / Ranking ----------------
def evaluate(it, home, studio):
    if it["postcode"] not in CENTROIDS or not it["url"]:
        return None
    p = it["price"]
    if p is None or p > MAX_PRICE_HARD or EXCLUDE.search(it.get("text", "")):
        return None
    if it["area"] is not None and it["area"] < MIN_AREA:
        return None
    if it["rooms"] is not None and it["rooms"] > MAX_ROOMS:
        return None
    pt = it["point"] or CENTROIDS[it["postcode"]]
    d = dist_to_segment_km(pt, home, studio)
    if d > MAX_RADIUS_KM:
        return None
    it.update(dist=d, exact=it["point"] is not None, top=d <= TOP_RADIUS_KM and p <= MAX_PRICE_IDEAL,
              key=f"{it['postcode']}|{round(it['area'])}|{round(p)}" if it["area"] else None)
    return it


def abloese_hint(url):
    try:
        t = fetch(url).lower()
    except Exception:
        return False
    if "ablöse" not in t and "abloese" not in t:
        return False
    return not re.search(r"(keine|ohne|entfällt|frei von)\s+ablöse|ablösefrei|ablöse\s*:?\s*(0|nein|keine)", t)


def fmt(it):
    flag = "🔥 TOP" if it["top"] else ("💶 über Wunschpreis" if it["price"] > MAX_PRICE_IDEAL else "🏠")
    n = lambda v, u: f"{v:g} {u}" if v is not None else f"? {u}"
    maps = "https://www.google.com/maps/search/?api=1&query=" + (
        f"{it['point'][0]},{it['point'][1]}" if it["point"] else f"{it['postcode']}+Wien")
    ab = "\n⚠️ Ablöse erwähnt, bitte prüfen" if it.get("abloese") else ""
    return (f"{flag} {it['price']:g} € | {n(it['area'], 'm²')} | {n(it['rooms'], 'Zi')} | {it['source']}\n"
            f"{it['postcode']} {it['location']} | ~{it['dist']:.1f} km zur Linie Wohnung–Studio"
            f"{'' if it['exact'] else ' (grob)'}\n{it['title']}\n{it['url']}\n{maps}{ab}")


# ---------------- Telegram ----------------
def send(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if DRY or not token or not chat:
        print("-----\n" + text)
        return
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=20)
    if not r.ok:
        print(f"[telegram] {r.status_code} {r.text}", file=sys.stderr)
    time.sleep(1)


def get_chat_id():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN fehlt")
    res = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
    ids = {(u["message"]["chat"]["id"], u["message"]["chat"].get("first_name", ""))
           for u in res.get("result", []) if "message" in u}
    print("\n".join(f"chat_id={i}  ({name})" for i, name in ids) or
          "Keine Nachrichten gefunden: schreib deinem Bot zuerst irgendetwas und versuch es nochmal.")


# ---------------- Ablauf ----------------
def run_once(dump=None):
    first_run = not SEEN_FILE.exists()
    seen, health = load(SEEN_FILE), load(HEALTH_FILE)
    home, studio = geocode(HOME_ADDRESS), geocode(STUDIO_ADDRESS)

    items, silent = {}, []
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as ex:
        futs = [(s, ex.submit(collect_source, s, None, PAGES_PER_DISTRICT, dump)) for s in SOURCES]
        for s, f in futs:
            try:
                found, errs = f.result()
            except Exception as e:
                found, errs = {}, [str(e)]
            for e in errs[:3]:
                print(f"[{s['name']}] {e}", file=sys.stderr)
            print(f"[{s['name']}] {len(found)} Inserate")
            items.update(found)
            h = health.setdefault(s["name"], {"empty": 0, "warned": False})
            if found:
                h.update(empty=0, warned=False)
            else:
                h["empty"] += 1
                if h["empty"] >= EMPTY_RUNS_BEFORE_WARNING and not h["warned"]:
                    silent.append(s["name"])
                    h["warned"] = True

    hits = [e for it in items.values() if it["id"] not in seen and (e := evaluate(it, home, studio))]
    hits.sort(key=lambda x: (not x["top"], x["dist"], x["price"]))
    keys = {k for k in seen if k.startswith("key:")}
    uniq = []
    for h in hits:  # gleiche Wohnung auf mehreren Portalen nur einmal melden
        k = "key:" + h["key"] if h["key"] else None
        if k and k in keys:
            continue
        if k:
            keys.add(k)
        uniq.append(h)
    hits = uniq

    to_send = hits[:5] if first_run else hits
    if first_run:
        send(f"✅ Wohnungsmonitor läuft. {len(hits)} passende Inserate aktuell, hier die 5 besten:")
    for it in to_send:
        it["abloese"] = abloese_hint(it["url"])
        send(fmt(it))
    if silent:
        send("⚠️ Diese Quellen liefern seit mehreren Läufen nichts mehr (Blockade oder geänderte "
             "Seite): " + ", ".join(silent))

    if not DRY:
        now = datetime.now().isoformat(timespec="seconds")
        for i in items:
            seen.setdefault(i, now)
        for k in keys:
            seen.setdefault(k, now)
        cutoff = (datetime.now() - timedelta(days=60)).isoformat()
        SEEN_FILE.write_text(json.dumps({k: v for k, v in seen.items() if v > cutoff}))
        HEALTH_FILE.write_text(json.dumps(health))
    print(f"{len(to_send)} Nachrichten gesendet, {len(items)} Inserate insgesamt")


def check():
    home, studio = geocode(HOME_ADDRESS), geocode(STUDIO_ADDRESS)
    dump = HERE / "debug"
    print(f"{'Quelle':<13}{'verifiziert':<12}{'Inserate':<9}{'mit Preis':<10}{'mit m²':<8}{'mit Zi':<7}Hinweis")
    for s in SOURCES:
        items, errs = collect_source(s, ["1160"], 1, dump)
        v = list(items.values())
        row = (len(v), sum(i["price"] is not None for i in v), sum(i["area"] is not None for i in v),
               sum(i["rooms"] is not None for i in v))
        print(f"{s['name']:<13}{'ja' if s['verified'] else 'nein':<12}{row[0]:<9}{row[1]:<10}{row[2]:<8}{row[3]:<7}"
              f"{errs[0] if errs else 'ok'}")
        for i in v[:2]:
            print(f"    z.B. {i['price']} € | {i['area']} m² | {i['rooms']} Zi | {i['url']}")
    print(f"\nHTML der abgerufenen Seiten liegt in {dump}/ (bei Problemen hierher schicken).")


def main():
    global DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--loop", type=int, metavar="SEKUNDEN")
    ap.add_argument("--get-chat-id", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--dump", action="store_true", help="HTML aller Seiten nach ./debug/ speichern")
    a = ap.parse_args()
    DRY = a.dry_run
    if a.get_chat_id:
        return get_chat_id()
    if a.test_telegram:
        return send("👋 Wohnungsmonitor: Telegram funktioniert.")
    if a.check:
        return check()
    dump = HERE / "debug" if a.dump else None
    if a.loop:
        while True:
            try:
                run_once(dump)
            except Exception as e:
                print(f"[fehler] {e}", file=sys.stderr)
            time.sleep(a.loop * random.uniform(0.8, 1.2))
    run_once(dump)


if __name__ == "__main__":
    main()
