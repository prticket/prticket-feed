#!/usr/bin/env python3
"""
PRticket front-page feed builder.

Reads the public events front page on boletos.prticket.com (palco4), opens each
event page, and writes events.json for the new front page:

    python3 build_events.py --out ../events.json

Only the Python 3.9+ standard library is needed. Run it on a schedule (cron,
GitHub Actions, etc.); see README.md.

Safety rules:
  * If the front page can't be read or yields no events, events.json is NOT
    overwritten (the site keeps showing the last good feed).
  * If one event page fails, the previous entry for that event is kept.
  * Past dates are dropped; events with no upcoming date are left out unless
    overrides.json gives them an 'ongoing' label (park entry, rentals, passes).
  * Events marked "Cancelado" on palco4 go in a separate "cancelled" list (shown with a
    Cancelado label until their date passes, so buyers don't have to call to ask).

Per-event fixes (category, featured, hidden, dates) go in overrides.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = "https://boletos.prticket.com/events"
LANG = "es"
TZ = ZoneInfo("America/Puerto_Rico")
USER_AGENT = "PRticket-FrontPage-Feed/1.0 (+https://www.prticket.com)"
HERE = Path(__file__).resolve().parent

# Paths under /events/<lang>/ that are site pages, not events.
NON_EVENT_SLUGS = {
    "frontpage", "search", "registroUsuario", "contactaConNosotros",
    "privacyPolicy", "cookiePolicy", "comprarEvento", "legalInformation",
    "empresa", "img_web", "eventosRecinto",
}

CATEGORIES = [
    {"id": "conciertos", "label": "Conciertos"},
    {"id": "teatro", "label": "Teatro"},
    {"id": "deportes", "label": "Deportes"},
    {"id": "festivales", "label": "Expos y Festivales"},
    {"id": "comedia", "label": "Comedia"},
    {"id": "gastronomia", "label": "Gastronomía"},
    {"id": "familia", "label": "Familia y Recreación"},
    {"id": "otros", "label": "Más eventos"},
]
CATEGORY_IDS = {c["id"] for c in CATEGORIES}

# First matching rule wins. Matched against the event's tags + title
# (accents removed, lower case) — never the venue name, since venues like
# "Café Teatro El Shorty" host comedy too.
CATEGORY_RULES = [
    ("teatro", ["musical"]),  # "Trolls Jr The Musical" is theatre, not a concert
    ("comedia", ["comedia", "impro", "stand up", "stand-up", "standup", "humor"]),
    ("deportes", ["deporte", "baloncesto", "boxeo", "pelea", "beisbol", "voleibol",
                  "futbol", "pickle", "tenis", "bsn", "lucha", "maraton", "carrera"]),
    ("gastronomia", ["gastronom", "burger", "hamburguesa", "food", "culinar", "vino",
                     "cerveza", "beer", "pizza", "vegan", "cocina", "chef", "sabor"]),
    ("conciertos", ["concierto", "musica", "orquesta", "merengue", "tributo", "bailable",
                    "tuna", "en vivo", "tour", "live"]),
    ("festivales", ["festival", "fest", "expo", "convencion", "feria", "weekend",
                    "congreso", "summit", "con "]),
    ("teatro", ["teatro", "obra", "magia", "danza", "ballet", "musical",
                "nutcracker", "cascanueces", "opera"]),
    ("familia", ["parque", "gazebo", "area de juegos", "ninos", "familia"]),
]

MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}
WEEKDAYS = {  # Python: Monday == 0
    "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4,
    "sabado": 5, "sabados": 5, "domingo": 6, "domingos": 6,
}
PLURAL_DAY = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábados", "domingos"]
MONTH_RE = "|".join(MONTHS)
DATE_RE = re.compile(
    rf"(\d{{1,2}})\s+de\s+({MONTH_RE})(?:\s+(?:de|del)\s+(\d{{4}}))?", re.I)
TIME_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b\.?", re.I)
PRICE_RE = re.compile(r"\$\s?(\d{1,4}(?:[.,]\d{2})?)")
DATE_MARKERS = ("🗓", "📅")
RECURRING_RE = re.compile(r"todos\s+los\s+(lunes|martes|miercoles|jueves|viernes|sabados?|domingos?)", re.I)
TIME_ONLY_RE = re.compile(r"^[\W_]*\d{1,2}(?::\d{2})?\s*[ap]\.?\s*m\b", re.I)
SECTION_HEADS = ("fechas del evento", "lugar del evento", "sobre tus boletos", "precios y secciones",
                 "informacion del evento", "information about the event")
RECURRING_COUNT = 8  # how many upcoming occurrences to list for weekly shows
MAX_DATES = 30


def fold(text: str) -> str:
    """Lower case and strip accents for matching."""
    text = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn").lower()


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
class Source:
    """Reads pages from the live site, or from a folder of saved .html files."""

    def __init__(self, source_dir: str | None, delay: float):
        self.dir = Path(source_dir) if source_dir else None
        self.delay = delay

    def page_url(self, slug: str) -> str:
        return f"{BASE}/{LANG}/{slug}"

    def get(self, slug: str) -> str:
        if self.dir:
            return (self.dir / f"{slug}.html").read_text(encoding="utf-8")
        url = self.page_url(slug)
        last_err = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": USER_AGENT, "Accept-Language": "es-PR,es;q=0.9"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = resp.read().decode(resp.headers.get_content_charset() or "utf-8", "replace")
                time.sleep(self.delay)
                return body
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"could not fetch {url}: {last_err}")

    def get_url(self, url: str) -> str:
        """Any other file on the site (absolute or relative to the front page)."""
        if self.dir:
            name = url.rstrip("/").split("/")[-1].split("?")[0]
            return (self.dir / name).read_text(encoding="utf-8")
        url = urllib.parse.urljoin(self.page_url("frontpage"), url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "es-PR,es;q=0.9"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode(resp.headers.get_content_charset() or "utf-8", "replace")


# --------------------------------------------------------------------------
# HTML parsing
# --------------------------------------------------------------------------
BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
              "tr", "td", "section", "article", "header", "footer", "table", "blockquote"}


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.h1: list[str] = []
        self.links: list[dict] = []
        self._chunks: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._link: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag == "meta":
            key = a.get("property") or a.get("name")
            if key and a.get("content") is not None:
                self.meta.setdefault(key.lower(), a["content"])
        elif tag == "title":
            self._in_title = True
        elif tag == "h1":
            self._in_h1 = True
            self._h1_buf = []
        elif tag == "a":
            self._link = {"href": a.get("href") or "", "title": a.get("title") or "", "text": "",
                          "cls": a.get("class") or ""}
        if tag == "hr":
            self._chunks.append("\n---\n")
        elif tag in BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False
            text = " ".join("".join(self._h1_buf).split())
            if text:
                self.h1.append(text)
        elif tag == "a" and self._link is not None:
            self._link["text"] = " ".join(self._link["text"].split())
            self.links.append(self._link)
            self._link = None
        if tag in BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        if self._in_h1:
            self._h1_buf.append(data)
        if self._link is not None:
            self._link["text"] += data
        self._chunks.append(data)

    def lines(self) -> list[str]:
        text = "".join(self._chunks).replace("\xa0", " ").replace("​", "")
        out = []
        for raw in text.split("\n"):
            line = " ".join(raw.split()).strip("*_ ")
            if line:
                out.append(line)
        return out


def parse(html_text: str) -> PageParser:
    p = PageParser()
    p.feed(html_text)
    p.close()
    return p


def event_slugs(frontpage_html: str) -> list[str]:
    seen, out = set(), []
    for m in re.finditer(r'href=["\'](?:https?://boletos\.prticket\.com)?/events/(?:es/|en/)?([A-Za-z0-9_\-]+)/?["\'?#]', frontpage_html):
        slug = m.group(1)
        if slug in NON_EVENT_SLUGS or slug in ("es", "en") or slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
    return out


def search_data(front_html: str, source) -> dict:
    """palco4's 'EventsInformationForSearchEngine' data file, linked from every page: every event's slug
    and venue address. Returns {slug: {venue, street, locality, region}} in palco4's order."""
    m = re.search(r'src=["\']([^"\']*EventsInformationForSearchEngine[^"\']*)', front_html)
    if not m:
        return {}
    text = source.get_url(html.unescape(m.group(1)))
    data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    out = {}
    for e in data.get("events", []):
        slug = str(e.get("urlF") or "").strip("/")
        if re.fullmatch(r"[A-Za-z0-9_\-]+", slug) and slug not in NON_EVENT_SLUGS and slug not in out:
            clean = lambda v: " ".join(str(v or "").split()) or None
            out[slug] = {"venue": clean(e.get("nR")), "street": clean(e.get("dR")),
                         "locality": clean(e.get("pbR")), "region": clean(e.get("prR"))}
    return out


def describe_page(front_html: str) -> str:
    """One line about what the front page looked like, for the log when no events are found."""
    title = re.search(r"<title[^>]*>(.*?)</title>", front_html, re.S | re.I)
    hrefs = re.findall(r'href=["\']([^"\']*events[^"\']*)["\']', front_html)[:5]
    flags = [w for w in ("cf-challenge", "Just a moment", "captcha", "Access denied", "Attention Required") if w.lower() in front_html.lower()]
    return (f"{len(front_html)} chars, title={title.group(1).strip()[:80] if title else None!r}, "
            f"'/events/' x{front_html.count('/events/')}, sample hrefs={hrefs}, blocked-page markers={flags}")


# --------------------------------------------------------------------------
# Field extraction
# --------------------------------------------------------------------------
def parse_time(text: str):
    m = TIME_RE.search(text or "")
    if not m:
        return None
    h, mins, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if not (1 <= h <= 12 and 0 <= mins < 60):
        return None
    if ap == "p" and h != 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return dt.time(h, mins)


def resolve_year(day: int, month: int, year: str | None, today: dt.date) -> dt.date | None:
    try:
        if year:
            return dt.date(int(year), month, day)
        d = dt.date(today.year, month, day)
        if d < today - dt.timedelta(days=120):  # "5 de enero" seen in November → next year
            d = dt.date(today.year + 1, month, day)
        return d
    except ValueError:
        return None


def time_near(lines: list[str], i: int):
    """Time on the date's own line, or on one of the next lines that start with ⏰."""
    t = parse_time(DATE_RE.sub("", lines[i]))
    if t:
        return t
    for j in range(i + 1, min(i + 4, len(lines))):
        if DATE_RE.search(lines[j]) or RECURRING_RE.search(fold(lines[j])):
            break
        if lines[j].startswith("⏰") or "hora" in fold(lines[j])[:8] or TIME_ONLY_RE.match(lines[j]):
            t = parse_time(lines[j])
            if t:
                return t
    return None


def section(lines: list[str], head: str) -> list[str]:
    """Lines of one of palco4's fixed sections (e.g. 'FECHAS DEL EVENTO'), up to the next one."""
    start = next((i for i, l in enumerate(lines) if fold(l).strip(" :") == head), None)
    if start is None:
        return []
    out = []
    for l in lines[start + 1:]:
        if fold(l).strip(" :") in SECTION_HEADS or fold(l).startswith("prticket: servicio"):
            break
        out.append(l)
    return out


def extract_dates(lines: list[str], today: dt.date):
    """Dates from palco4's 'FECHAS DEL EVENTO' section when present, else from the description."""
    fixed = section(lines, "fechas del evento")
    if fixed:
        dates, recurring = _extract_dates(fixed, today)
        if dates:
            return dates, None
    return _extract_dates(lines, today)


def _extract_dates(lines: list[str], today: dt.date):
    """Returns (list of (date, time|None), recurring_label|None)."""
    marked = [i for i, l in enumerate(lines) if l.startswith(DATE_MARKERS) or any(m in l for m in DATE_MARKERS)]
    candidates = marked or list(range(len(lines)))
    found: list[tuple[dt.date, dt.time | None]] = []
    recurring = None

    for i in candidates:
        line = lines[i]
        folded = fold(line)

        rec = RECURRING_RE.search(folded)
        if rec:
            wd = WEEKDAYS[rec.group(1)]
            t = time_near(lines, i)
            d = today + dt.timedelta(days=(wd - today.weekday()) % 7)
            for k in range(RECURRING_COUNT):
                found.append((d + dt.timedelta(weeks=k), t))
            recurring = "Todos los " + PLURAL_DAY[wd]
            continue

        matches = list(DATE_RE.finditer(line))
        if not matches:
            continue

        # "viernes y sábados desde el 2 de octubre hasta 31 de octubre"
        if "desde" in folded and "hasta" in folded and len(matches) >= 2:
            days = {WEEKDAYS[w] for w in re.findall(r"\b(" + "|".join(WEEKDAYS) + r")\b", folded)}
            start = resolve_year(int(matches[0].group(1)), MONTHS[matches[0].group(2).lower()], matches[0].group(3), today)
            end = resolve_year(int(matches[-1].group(1)), MONTHS[matches[-1].group(2).lower()], matches[-1].group(3) or matches[0].group(3), today)
            if start and end and end >= start:
                t = time_near(lines, i)
                d = start
                while d <= end:
                    if not days or d.weekday() in days:
                        found.append((d, t))
                    d += dt.timedelta(days=1)
                continue

        t = time_near(lines, i)
        for m in matches:
            d = resolve_year(int(m.group(1)), MONTHS[m.group(2).lower()], m.group(3), today)
            if d:
                found.append((d, t))

    timed_days = {d for d, t in found if t is not None}
    found = [(d, t) for d, t in found if t is not None or d not in timed_days]  # same day with and without a time
    uniq = sorted(set(found), key=lambda x: (x[0], x[1] or dt.time(0, 0)))
    return uniq, recurring


AMOUNT_RE = re.compile(r"(?<![\d.])(\d{1,4}\.\d{2})(?![\d.])")


def extract_prices(lines: list[str]):
    """Lowest price, and whether IVU/fees are extra. palco4's 'Precios y Secciones' first."""
    fixed = section(lines, "precios y secciones")
    if fixed:
        amounts = [float(a) for l in fixed for a in AMOUNT_RE.findall(l)]
        amounts = [a for a in amounts if a > 0] or amounts
        if amounts:
            folded = fold(" ".join(fixed))
            extra = ("+ ivu" in folded or "+ivu" in folded or "+ c.s" in folded) and "incluid" not in folded
            return min(amounts), extra
    return _extract_prices_from_text(lines)


def _extract_prices_from_text(lines: list[str]):
    """Lowest price in the 'Precio(s):' part of the description."""
    start = next((i for i, l in enumerate(lines) if re.match(r"^\W*precios?\b", fold(l))), None)
    if start is None:
        return None, False
    prices, extra = [], False
    for line in lines[start:start + 25]:
        if line.startswith("---") and prices:
            break
        for m in PRICE_RE.finditer(line):
            prices.append(float(m.group(1).replace(",", ".")))
        f = fold(line)
        if "+ ivu" in f or "+ivu" in f or "+ c.s" in f:
            extra = True
    return (min(prices) if prices else None), extra


def extract_location(lines: list[str]) -> str | None:
    for line in lines:
        if line.startswith("📍"):
            loc = line.lstrip("📍").strip(" :")
            loc = re.sub(r",?\s*Puerto Rico\s*$", "", loc, flags=re.I)
            loc = re.sub(r"\s+en\s+(?=[A-ZÁÉÍÓÚÑ])", ", ", loc, count=1)  # "Teatro Tapia en Viejo San Juan"
            return loc or None
    return None


def money(v: float | None) -> str | None:
    if v is None:
        return None
    if v == 0:
        return "Gratis"
    return f"${v:,.0f}" if float(v).is_integer() else f"${v:,.2f}"


def classify(tags: list[str], title: str, venue: str) -> str:
    hay = fold(" ".join(tags) + " " + title)
    for cat, words in CATEGORY_RULES:
        if any(w in hay for w in words):
            return cat
    if "teatro" in fold(venue):
        return "teatro"
    return "otros"


def build_event(slug: str, page_html: str, source: Source, today: dt.date, now: dt.datetime, override: dict):
    p = parse(page_html)
    lines = p.lines()
    og_title = html.unescape(p.meta.get("og:title") or p.title or "").strip()
    title = p.h1[0] if p.h1 else og_title
    venue = ""
    if " - " in og_title:
        head, venue = og_title.rsplit(" - ", 1)
        if not p.h1:
            title = head
    title = override.get("title", title).strip()

    tags = [t.strip() for t in (p.meta.get("keywords") or "").split(",")]
    tags += [p.meta.get("og:tag") or ""]
    tags = [t for t in dict.fromkeys(tags) if t and "prticket" not in t.lower()]

    image = p.meta.get("og:image") or ""
    banner = image.replace("/m_poster.", "/m_banner.") if "/m_poster." in image else ""

    buy_id, status = None, "on_sale"
    for link in p.links:
        m = re.search(r"comprarEvento\?idEvento=(\d+)", link["href"])
        if m:
            buy_id = buy_id or m.group(1)
            label = fold(link["title"] + " " + link["text"])
            if "cancelad" in label or "cancelled" in label or "canceled" in label:
                status = "cancelled"
            elif "coming soon" in label or "proximamente" in label:
                status = "coming_soon"
            elif "agotado" in label or "sold out" in label:
                status = "sold_out"
    for link in p.links:
        label = fold(link["text"] or link["title"]).strip()
        if label in ("cancelado", "cancelada", "cancelled", "canceled", "evento cancelado", "suspendido"):
            status = "cancelled"
        elif status == "on_sale" and label in ("agotado", "sold out"):
            status = "sold_out"
        elif status == "on_sale" and label in ("coming soon", "proximamente"):
            status = "coming_soon"
    # palco4 puts the real state in inline variables; the button text in the HTML is only a
    # placeholder ("Próximamente") that its JavaScript replaces once a countdown sale has opened.
    m = re.search(r"sale_status\s*=\s*['\"]?(\d)", page_html)
    if m and status != "cancelled":
        code = int(m.group(1))
        start = re.search(r"initSaleDateLong\s*=\s*['\"]?(-?\d+)", page_html)
        opens_later = bool(start and int(start.group(1)) > 0)
        if code == 2 or (code == 5 and opens_later):
            status = "coming_soon"
        elif code == 3:
            status = "sold_out"
        elif code == 4:  # custom button text typed in the backoffice
            btn = " ".join(fold(l["text"] + " " + l["title"]) for l in p.links
                           if "buybutton" in l["cls"].lower() or "comprarEvento" in l["href"])
            if re.search(r"cancelad|cancel+ed|suspendid", btn):
                status = "cancelled"
            elif re.search(r"agotad|sold\s*out", btn):
                status = "sold_out"
            elif re.search(r"\bco\w*\s*soon|proxim", btn):  # also catches typos like "Cominmg Soon"
                status = "coming_soon"
            else:
                status = "on_sale"
        else:  # 0 on sale, 1 box office only, 5 countdown already finished
            status = "on_sale"
    status = override.get("status", status)

    if override.get("dates"):
        raw = [dt.datetime.fromisoformat(s) for s in override["dates"]]
        dates = [(d.date(), d.time() if (d.hour or d.minute) else None) for d in raw]
        recurring = override.get("recurring_label")
    else:
        dates, recurring = extract_dates(lines, today)
        recurring = override.get("recurring_label", recurring)

    upcoming = []
    for d, t in dates:
        start = dt.datetime.combine(d, t or dt.time(23, 59), TZ)
        if start >= now - dt.timedelta(hours=3):
            upcoming.append({
                "start": dt.datetime.combine(d, t or dt.time(0, 0), TZ).isoformat(),
                "has_time": t is not None,
            })
    upcoming = upcoming[:MAX_DATES]

    price_from, fees_extra = extract_prices(lines)
    if "price_from" in override:
        price_from = override["price_from"]
    min_age = None
    m = re.search(r"(?:edad m[ií]nima|recommended age|edad recomendada)\s*:?\s*(\d{1,2})", " ".join(lines), re.I)
    if m:
        min_age = int(m.group(1))

    category = override.get("category") or classify(tags, title, venue)
    if category not in CATEGORY_IDS:
        category = "otros"
    featured = bool(override.get("featured", any(fold(t) in ("recomendados", "recommended") for t in tags)))

    return {
        "slug": slug,
        "id": buy_id,
        "title": title,
        "venue": venue or None,
        "location": override.get("location") or extract_location(lines) or venue or None,
        "category": category,
        "tags": tags,
        "dates": upcoming,
        "next": upcoming[0]["start"] if upcoming else None,
        "date_count": len(dates) if not recurring else None,
        "recurring": recurring,
        "ongoing": override.get("ongoing"),
        "price_from": price_from,
        "price_label": money(price_from),
        "fees_extra": fees_extra,
        "status": status,
        "min_age": min_age,
        "featured": featured,
        "kids": bool(override.get("kids", category == "familia")),
        "badge": override.get("badge"),
        "image": image or None,
        "banner": override.get("banner", banner) or None,
        "url": source.page_url(slug),
        "buy_url": f"{BASE}/{LANG}/comprarEvento?idEvento={buy_id}" if buy_id else source.page_url(slug),
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_atomic(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".events-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.chmod(tmp, 0o644)  # readable by the web server
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(HERE.parent / "events.json"), help="where to write events.json")
    ap.add_argument("--overrides", default=str(HERE / "overrides.json"))
    ap.add_argument("--source-dir", help="read saved pages (frontpage.html, <slug>.html) instead of the live site")
    ap.add_argument("--today", help="pretend today is YYYY-MM-DD (testing)")
    ap.add_argument("--delay", type=float, default=0.6, help="seconds between page requests")
    args = ap.parse_args(argv)

    now = dt.datetime.now(TZ)
    if args.today:
        now = dt.datetime.combine(dt.date.fromisoformat(args.today), dt.time(12, 0), TZ)
    today = now.date()

    out = Path(args.out)
    raw_overrides = load_json(Path(args.overrides), {})
    overrides = {k: v for k, v in raw_overrides.items() if not k.startswith("_")}
    prev_data = load_json(out, {})
    previous = {e["slug"]: e for e in prev_data.get("events", []) + prev_data.get("cancelled", [])}
    source = Source(args.source_dir, args.delay)

    try:
        front = source.get("frontpage")
    except Exception as err:  # noqa: BLE001
        print(f"ERROR reading front page: {err}. events.json left unchanged.", file=sys.stderr)
        return 1

    slugs = event_slugs(front)
    try:
        info = search_data(front, source)
    except Exception as err:  # noqa: BLE001
        info = {}
        print(f"Could not read palco4's search-engine event list: {err}")
    if not slugs:
        print("Front page had no event links: " + describe_page(front))
        slugs = list(info)
        print(f"Using palco4's search-engine event list instead: {len(slugs)} events")
    # Venues listed in overrides.json "_venues" ({"328": "Abracadabra Counter Cafe"}): every event on
    # palco4's page for that venue is included and tagged with the venue number, for venue landing pages.
    venue_of: dict[str, list[int]] = {}
    for vid in raw_overrides.get("_venues", {}) or {}:
        try:
            vhtml = source.get_url(f"{BASE}/{LANG}/eventosRecinto?idRecinto={int(vid)}")
        except Exception as err:  # noqa: BLE001
            print(f"Could not read venue {vid}: {err}")
            continue
        found = event_slugs(vhtml)
        print(f"Venue {vid}: {len(found)} events")
        for s_ in found:
            venue_of.setdefault(s_, []).append(int(vid))
            if s_ not in slugs:
                slugs.append(s_)
    slugs += [s for s, o in overrides.items() if o.get("include") and s not in slugs]
    if not slugs:
        print("ERROR: no event links found on the front page. events.json left unchanged.", file=sys.stderr)
        return 1

    events, cancelled, problems = [], [], []
    for slug in slugs:
        ov = overrides.get(slug, {})
        if ov.get("hidden"):
            continue
        try:
            ev = build_event(slug, source.get(slug), source, today, now, ov)
        except Exception as err:  # noqa: BLE001
            problems.append(f"{slug}: {err}")
            ev = previous.get(slug)
            if ev:
                ev = dict(ev, dates=[d for d in ev.get("dates", []) if dt.datetime.fromisoformat(d["start"]) >= now - dt.timedelta(hours=3)])
                ev["next"] = ev["dates"][0]["start"] if ev["dates"] else None
        if not ev:
            continue
        if ev.get("status") == "cancelled":
            if ev["next"]:
                cancelled.append(ev)
                problems.append(f"{slug}: marked Cancelado on palco4, listed as cancelled")
            continue
        if not ev["next"] and not ev.get("ongoing"):
            problems.append(f"{slug}: no upcoming date found (add 'dates' or 'ongoing' in overrides.json if this is wrong)")
            continue
        events.append(ev)

    if not events:
        print("ERROR: no upcoming events parsed. events.json left unchanged.", file=sys.stderr)
        for p in problems:
            print("  - " + p, file=sys.stderr)
        return 1

    # palco4 sometimes fills every event's keywords with site-wide words
    # ("teatro, deportes y más en Puerto Rico."). A tag on most events says
    # nothing about any one of them: drop it and sort again by the rest.
    pool = events + cancelled
    if len(pool) >= 6:
        counts: dict[str, int] = {}
        for e in pool:
            for t in set(e["tags"]):
                counts[t] = counts.get(t, 0) + 1
        generic = {t for t, n in counts.items() if n >= 0.6 * len(pool)}
        if generic:
            print("Ignoring site-wide tags: " + ", ".join(sorted(generic)))
            for e in pool:
                e["tags"] = [t for t in e["tags"] if t not in generic]
                ov = overrides.get(e["slug"], {})
                if not ov.get("category"):
                    e["category"] = classify(e["tags"], e["title"], e.get("venue") or "")
                    e["kids"] = bool(ov.get("kids", e["category"] == "familia"))

    # Dated events by next date; open-ended listings (park entry, rentals, passes) last.
    events.sort(key=lambda e: (e["next"] or "9999", e["title"]))
    cancelled.sort(key=lambda e: (e["next"], e["title"]))
    everything = events + cancelled
    for e in everything:  # venue address from palco4's records (for Google's event listings)
        a = info.get(e["slug"])
        if a and any(a.values()):
            e["address"] = a
        if e["slug"] in venue_of:
            e["venue_ids"] = venue_of[e["slug"]]
    if len(previous) == len(everything) and [previous.get(e["slug"]) for e in everything] == everything:
        print(f"No changes ({len(events)} events); {out} left as is.")
        return 0
    write_atomic(out, {
        "generated_at": now.isoformat(timespec="seconds"),
        "source": f"{BASE}/{LANG}/frontpage",
        "categories": CATEGORIES,
        "events": events,
        "cancelled": cancelled,  # read by the front page from Dec 2026 on; older copies ignore it
    })
    print(f"Wrote {len(events)} events to {out} ({len(slugs)} links on the front page)")
    for p in problems:
        print("  note: " + p)
    for e in everything:  # one line per event, to check a run at a glance
        when = (e["next"] or e.get("ongoing") or "")[:16]
        print(f"  {e['category']:<11} {when:<16} {e['price_label'] or '-':>7}  {e['status']:<11} {e['title']}  [{e['slug']}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
