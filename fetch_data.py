"""
fetch_data.py - downloads the free data the football estimates page needs.

Run by refresh.bat (or:  py fetch_data.py).  Uses only the Python standard library.

Sources (all free, all fetched politely: one request at a time, a pause between
requests, files cached so nothing is fetched more often than needed):

  football-data.co.uk   results, shots, expected goals (2026-27 only), bookmaker odds
                        for past matches, and fixtures.csv (odds for upcoming games,
                        usually published on Fridays for the weekend).
  fixturedownload.com   the fixture list (dates and kick-off times) for all 4 leagues.
  en.wikipedia.org      managerial changes tables (via the official MediaWiki API).
  fantasy.premierleague.com  injury / suspension flags, minutes, starts, goals for
                        Premier League players (the public Fantasy Premier League feed;
                        unofficial but free).  Nothing similar is free for the EFL.
  the-odds-api.com      OPTIONAL. Only used if you create a free key yourself and put it
                        in odds_api_key.txt.  Not needed.
"""
import csv, glob, io, json, os, sys, time, datetime, urllib.request, urllib.parse
from collections import defaultdict
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "data_raw")
os.makedirs(RAW, exist_ok=True)
UA = "PersonalFootballEstimates/1.0 (private, non-commercial home use; a few runs a day at most)"
LEAGUES = ["E0", "E1", "E2", "E3"]
FIXTURE_FEEDS = {"E0": "epl", "E1": "championship", "E2": "efl-league-one", "E3": "efl-league-two"}
WIKI_PAGES = {"E0": "Premier League", "E1": "EFL Championship", "E2": "EFL League One", "E3": "EFL League Two"}
FIRST_SEASON = 2014          # 2014-15; early seasons only warm up the team ratings


def log(*a):
    print(*a, flush=True)


def get(url, pause=1.5):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                data = r.read()
            time.sleep(pause)
            return data
        except Exception as e:
            log("   problem fetching", url, "-", e)
            time.sleep(5 * (attempt + 1))
    log("   GAVE UP on", url)
    return None


def season_start_year(today=None):
    today = today or datetime.date.today()
    return today.year if today.month >= 7 else today.year - 1


def save(name, data):
    with open(os.path.join(RAW, name), "wb") as f:
        f.write(data)


def age_hours(name):
    p = os.path.join(RAW, name)
    if not os.path.exists(p):
        return 1e9
    return (time.time() - os.path.getmtime(p)) / 3600


# ---------------------------------------------------------------- results
def fetch_results():
    cur = season_start_year()
    for y in range(FIRST_SEASON, cur + 1):
        code = f"{y % 100:02d}{(y + 1) % 100:02d}"
        for lg in LEAGUES:
            name = f"results_{code}_{lg}.csv"
            past = y < cur
            # past seasons never change once complete: fetch once.  Current season: every run.
            if past and os.path.exists(os.path.join(RAW, name)) and age_hours(name) < 24 * 400:
                continue
            if not past and age_hours(name) < 1:
                continue
            d = get(f"https://www.football-data.co.uk/mmz4281/{code}/{lg}.csv")
            if d:
                save(name, d)
                log("   results", code, lg, len(d), "bytes")


# ---------------------------------------------------------------- fixtures + odds
def fetch_fixtures():
    y = season_start_year()
    for lg, feed in FIXTURE_FEEDS.items():
        name = f"fixtures_{lg}.json"
        if age_hours(name) < 2:
            continue
        d = get(f"https://fixturedownload.com/feed/json/{feed}-{y}")
        if d:
            save(name, d)
            log("   fixtures", lg, len(d), "bytes")
    if age_hours("odds_fixtures.csv") >= 0.25:
        d = get("https://www.football-data.co.uk/fixtures.csv")
        if d:
            save("odds_fixtures.csv", d)
            log("   odds (football-data fixtures.csv)", len(d), "bytes")


DAYS_AHEAD = 7               # the page covers today and the 6 days after it


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def kickoffs(first_day, last_day):
    """[(UTC kick-off, league)] of all league games between two dates, from the fixture files."""
    kos = []
    for lg in LEAGUES:
        p = os.path.join(RAW, f"fixtures_{lg}.json")
        if not os.path.exists(p):
            continue
        for m in json.load(open(p, encoding="utf-8")):
            try:
                t = datetime.datetime.strptime(m["DateUtc"][:16], "%Y-%m-%d %H:%M")
            except Exception:
                continue
            if first_day <= t.date() <= last_day:
                kos.append((t, lg))
    return sorted(kos)


def odds_min_age(next_ko, now, remaining):
    """How old (hours) a league's odds may get before they are fetched again.  Each fetch costs
    1 request per league, from 500 a month, so it depends on how close the next kick-off is:
      from 80 minutes before a kick-off: every 25 minutes (line-ups come out and the odds move)
      within 24 hours: every 6 hours.   Further ahead: once a day.
    If the allowance is being used faster than it can last to the 1st of next month, it slows down."""
    hours = (next_ko - now).total_seconds() / 3600
    age = 0.4 if hours <= 80 / 60 else 6 if hours <= 24 else 23
    if remaining is not None:
        first = (now.date().replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
        per_day = (remaining - 10) / max((first - now.date()).days, 1)
        if per_day < 4:
            age *= 4
        elif per_day < 8:
            age *= 2
    return age


def fetch_odds_api():
    """Up-to-date odds from The Odds API (your free key), league by league, only for leagues with a
    game in the next 7 days.  See odds_min_age for how often.  Only games that have not kicked off
    are asked for: once a game starts, its last pre-match odds are kept (never in-play prices).
    If the allowance runs out, the page falls back to football-data.co.uk's odds."""
    keyfile = os.path.join(HERE, "odds_api_key.txt")
    if not os.path.exists(keyfile):
        return
    key = open(keyfile, encoding="utf-8").read().strip()
    if not key:
        return
    now = utc_now()
    today = now.date()
    end_day = today + datetime.timedelta(days=DAYS_AHEAD - 1)
    nxt = {}
    for t, lg in kickoffs(today, end_day):
        if t > now and lg not in nxt:
            nxt[lg] = t
    if not nxt:
        log("   no league games left in the next 7 days, skipping")
        return
    meta_path = os.path.join(RAW, "odds_api_meta.json")
    meta = json.load(open(meta_path, encoding="utf-8")) if os.path.exists(meta_path) else {}
    if meta.get("month") != now.strftime("%Y-%m"):       # the allowance resets every month
        meta["month"] = now.strftime("%Y-%m")
        if (meta.get("remaining") or 500) < 100:
            meta["remaining"] = None                     # unknown until the next reply tells us
    fetched = meta.setdefault("fetched", {})
    path = os.path.join(RAW, "odds_api.json")
    saved = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    end = datetime.datetime.combine(end_day, datetime.time(23, 59)).strftime("%Y-%m-%dT%H:%M:%SZ")
    keep_from = (now - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sports = {"E0": "soccer_epl", "E1": "soccer_efl_champ",
              "E2": "soccer_england_league1", "E3": "soccer_england_league2"}
    n_fetched = 0
    for lg, ko in nxt.items():
        remaining = meta.get("remaining")
        if remaining is not None and remaining < 8:
            log(f"   only {remaining} requests left this month: not fetching (resets monthly)")
            break
        if lg in fetched:
            age = (now - datetime.datetime.fromisoformat(fetched[lg])).total_seconds() / 3600
            if age < odds_min_age(ko, now, remaining):
                continue
        q = urllib.parse.urlencode({"apiKey": key, "regions": "uk", "markets": "h2h", "oddsFormat": "decimal",
                                    "commenceTimeFrom": start, "commenceTimeTo": end})
        req = urllib.request.Request(f"https://api.the-odds-api.com/v4/sports/{sports[lg]}/odds/?{q}", headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                events = json.loads(r.read())
                rem = r.headers.get("x-requests-remaining")
            if rem is not None:
                meta["remaining"] = int(float(rem))
            started = [e for e in saved.get(lg, []) if keep_from <= e.get("commence_time", "") <= start]
            saved[lg] = started + [e for e in events if e.get("commence_time", "") > start]
            fetched[lg] = now.isoformat(timespec="seconds")
            n_fetched += 1
        except Exception as e:
            log("   GAVE UP on The Odds API", sports[lg], "-", str(e).replace(key, "***"))
        time.sleep(1)
    if n_fetched:
        saved["_fetched"] = datetime.datetime.now().isoformat(timespec="minutes")
        save("odds_api.json", json.dumps(saved).encode())
        meta["last"] = saved["_fetched"]
    json.dump(meta, open(meta_path, "w", encoding="utf-8"))
    log(f"   The Odds API: fetched {n_fetched} of {len(nxt)} leagues (the rest are recent enough); "
        f"odds held for {sum(len(v) for k, v in saved.items() if k != '_fetched')} games; "
        f"{meta.get('remaining', '?')} requests left this month")


# ---------------------------------------------------------------- managers (Wikipedia)
class TableParser(HTMLParser):
    """Collects every wikitable as a grid, expanding rowspan/colspan, plus the
    nearest preceding heading so we can find the 'Managerial changes' table."""

    def __init__(self):
        super().__init__()
        self.tables, self.heading, self.in_h, self.stack = [], "", False, []
        self.cell = None
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("h2", "h3", "h4"):
            self.in_h, self.heading = True, ""
        elif tag == "table":
            self.stack.append({"heading": self.heading, "rows": [], "spans": {}})
        elif tag == "tr" and self.stack:
            self.stack[-1]["rows"].append([])
        elif tag in ("td", "th") and self.stack:
            self.cell = {"text": "", "rs": int(a.get("rowspan", "1").split(";")[0] or 1),
                         "cs": int(a.get("colspan", "1").split(";")[0] or 1)}
        elif tag in ("sup", "style") :
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("h2", "h3", "h4"):
            self.in_h = False
        elif tag in ("sup", "style") and self.skip:
            self.skip -= 1
        elif tag in ("td", "th") and self.stack and self.cell is not None:
            t = self.stack[-1]
            if t["rows"]:
                t["rows"][-1].append(self.cell)
            self.cell = None
        elif tag == "table" and self.stack:
            self.tables.append(self._grid(self.stack.pop()))

    def handle_data(self, data):
        if self.in_h:
            self.heading += data
        if self.cell is not None and not self.skip:
            self.cell["text"] += data

    @staticmethod
    def _grid(t):
        grid, pending = [], {}
        for raw in t["rows"]:
            row, col, it = [], 0, iter(raw)
            cells = list(raw)
            ci = 0
            while ci < len(cells) or col in pending:
                if col in pending:
                    txt, left = pending[col]
                    row.append(txt)
                    if left <= 1:
                        del pending[col]
                    else:
                        pending[col] = (txt, left - 1)
                    col += 1
                    continue
                c = cells[ci]; ci += 1
                txt = " ".join(c["text"].split())
                for _ in range(c["cs"]):
                    row.append(txt)
                    if c["rs"] > 1:
                        pending[col] = (txt, c["rs"] - 1)
                    col += 1
            grid.append(row)
        return {"heading": t["heading"].strip(), "grid": grid}


def fetch_managers():
    y = season_start_year()
    out = {}
    for yy in (y - 1, y):
        season = f"{yy}\u2013{(yy + 1) % 100:02d}"
        for lg, page in WIKI_PAGES.items():
            name = f"wiki_{yy}_{lg}.json"
            if yy < y and os.path.exists(os.path.join(RAW, name)):
                pass
            elif age_hours(name) < 6:
                pass
            else:
                title = f"{season} {page}"
                q = urllib.parse.urlencode({"action": "parse", "page": title, "prop": "text",
                                            "format": "json", "formatversion": "2", "redirects": "1"})
                d = get("https://en.wikipedia.org/w/api.php?" + q, pause=2)
                if not d:
                    continue
                html = json.loads(d).get("parse", {}).get("text", "")
                p = TableParser(); p.feed(html)
                rows = []
                for t in p.tables:
                    g = t["grid"]
                    if not g:
                        continue
                    hdr = [h.lower() for h in g[0]]
                    if any("outgoing" in h for h in hdr) and any("incoming" in h for h in hdr):
                        for r in g[1:]:
                            if len(r) >= len(hdr):
                                rows.append(dict(zip(g[0], r)))
                save(name, json.dumps(rows, ensure_ascii=False, indent=1).encode("utf-8"))
                log("   managers", title, len(rows), "changes")


# ---------------------------------------------------------------- Premier League injuries (FPL)
def fetch_fpl():
    if age_hours("fpl_slim.json") < 1:
        return
    d = get("https://fantasy.premierleague.com/api/bootstrap-static/")
    if not d:
        return
    j = json.loads(d)
    teams = {t["id"]: t["name"] for t in j["teams"]}
    pos = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
    gw_done = max([e["id"] for e in j["events"] if e.get("finished")] or [0])
    players = []
    for e in j["elements"]:
        players.append({
            "name": e["web_name"], "full": f'{e["first_name"]} {e["second_name"]}',
            "team": teams.get(e["team"]), "pos": pos.get(e["element_type"], "?"),
            "status": e["status"], "chance": e.get("chance_of_playing_next_round"),
            "news": e.get("news", ""), "news_added": e.get("news_added"),
            "minutes": e.get("minutes", 0), "starts": e.get("starts", 0),
            "goals": e.get("goals_scored", 0), "assists": e.get("assists", 0),
        })
    slim = {"fetched": datetime.datetime.now().isoformat(timespec="minutes"),
            "gameweeks_played": gw_done, "players": players}
    save("fpl_slim.json", json.dumps(slim, ensure_ascii=False).encode("utf-8"))
    # keep a small daily history of who was flagged, so we can spot players RETURNING
    hist_path = os.path.join(RAW, "fpl_flag_history.json")
    hist = json.load(open(hist_path, encoding="utf-8")) if os.path.exists(hist_path) else {}
    today = datetime.date.today().isoformat()
    hist[today] = [p["full"] + "|" + (p["team"] or "") for p in players if p["status"] in ("i", "s", "d", "n")]
    cutoff = (datetime.date.today() - datetime.timedelta(days=35)).isoformat()
    hist = {k: v for k, v in hist.items() if k >= cutoff}
    json.dump(hist, open(hist_path, "w", encoding="utf-8"))
    log("   Premier League player availability:", len(players), "players")


# ---------------------------------------------------------------- line-ups (Highlightly)
HL_LEAGUES = {33973: "E0", 34824: "E1", 35675: "E2", 36526: "E3"}
HL_DIR = os.path.join(RAW, "lineups")
HL_META = os.path.join(RAW, "highlightly_meta.json")


class HL:
    """Tiny client for Highlightly's free plan (100 requests a day, resets at midnight UTC)."""

    def __init__(self, key):
        self.key = key
        self.meta = json.load(open(HL_META, encoding="utf-8")) if os.path.exists(HL_META) else {}
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        if self.meta.get("day") != today:
            self.meta = {"day": today, "remaining": 100}
        self.used_this_run = 0

    @property
    def remaining(self):
        return self.meta.get("remaining", 100)

    def get(self, path, **q):
        if self.remaining <= 1:
            return None
        url = "https://soccer.highlightly.net" + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, headers={"x-rapidapi-key": self.key, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                data = json.loads(r.read())
                rem = r.headers.get("x-ratelimit-requests-remaining")
            self.meta["remaining"] = int(float(rem)) if rem is not None else self.remaining - 1
        except Exception as e:
            log("   GAVE UP on Highlightly", path, "-", str(e).replace(self.key, "***"))
            data = None
            self.meta["remaining"] = self.remaining - 1
        self.used_this_run += 1
        json.dump(self.meta, open(HL_META, "w", encoding="utf-8"))
        time.sleep(0.4)
        return data

    def matches_on(self, day, max_age_hours):
        """England's matches on a date, filtered to the four leagues (one request, cached)."""
        name = os.path.join("lineups", f"matches_{day}.json")
        if os.path.exists(os.path.join(RAW, name)) and age_hours(name) < max_age_hours:
            return json.load(open(os.path.join(RAW, name), encoding="utf-8"))
        out, offset = [], 0
        while True:
            d = self.get("/matches", date=day, countryName="England", timezone="Europe/London",
                         limit=100, offset=offset)
            if not d:
                return None
            out += [m for m in d.get("data", []) if m.get("league", {}).get("id") in HL_LEAGUES]
            total = (d.get("pagination") or {}).get("totalCount", 0)
            offset += 100
            if offset >= total:
                break
        slim = [{"id": m["id"], "lg": HL_LEAGUES[m["league"]["id"]], "date": m["date"],
                 "home": m["homeTeam"]["name"], "away": m["awayTeam"]["name"],
                 "home_id": m["homeTeam"]["id"], "away_id": m["awayTeam"]["id"],
                 "state": (m.get("state") or {}).get("description", "")} for m in out]
        save(name, json.dumps(slim).encode())
        return slim

    def lineup(self, match):
        """Line-up for one match, saved once complete (11 starters each side)."""
        name = os.path.join("lineups", f"lineup_{match['id']}.json")
        p = os.path.join(RAW, name)
        if os.path.exists(p):
            return json.load(open(p, encoding="utf-8"))
        d = self.get(f"/lineups/{match['id']}")
        if not d:
            return None
        ok = all(sum(len(r) for r in (d.get(s) or {}).get("initialLineup", [])) == 11 for s in ("homeTeam", "awayTeam"))
        if not ok:
            return None
        rec = {"match": match, "lineup": d, "saved": datetime.datetime.now().isoformat(timespec="minutes")}
        save(name, json.dumps(rec, ensure_ascii=False).encode("utf-8"))
        return rec


def fetch_lineups():
    """On a matchday: confirmed line-ups from 40 minutes before each kick-off (when Highlightly has them).
    Every run also quietly builds up past line-ups for the whole season, newest first, so we know
    who each team's regulars are now and were before any long injury.  (About 900 games a season;
    at roughly 50-90 a day this takes 2-3 weeks to complete, the most recent weeks first.)  Keeps within the free 100 requests a day."""
    keyfile = os.path.join(HERE, "highlightly_key.txt")
    if not os.path.exists(keyfile):
        return
    key = open(keyfile, encoding="utf-8").read().strip()
    if not key:
        return
    os.makedirs(HL_DIR, exist_ok=True)
    hl = HL(key)
    now_utc = utc_now()
    today_utc = now_utc.date()

    # 1) today's line-ups, on any day of the week
    pending = 0
    if kickoffs(today_utc, today_utc):
        ms = hl.matches_on(today_utc.isoformat(), 6) or []
        tries = hl.meta.setdefault("tries", {})
        misses = defaultdict(int)             # kick-off time -> line-ups not published yet, this run
        # least recently tried first, so one missing line-up can't hold up the others
        for m in sorted(ms, key=lambda m: tries.get(str(m["id"]), "")):
            ko = datetime.datetime.strptime(m["date"][:16], "%Y-%m-%dT%H:%M")   # UTC
            if os.path.exists(os.path.join(HL_DIR, f"lineup_{m['id']}.json")):
                continue
            if ko - datetime.timedelta(minutes=40) <= now_utc <= ko + datetime.timedelta(hours=2):
                # not published yet?  try again at most every 10 minutes, and once 5 games with the
                # same kick-off have nothing yet, leave the rest until next time, to save requests
                last = tries.get(str(m["id"]))
                recent = last and (now_utc - datetime.datetime.fromisoformat(last)).total_seconds() < 600
                if recent or misses[ko] >= 5:
                    pending += 1
                    continue
                tries[str(m["id"])] = now_utc.isoformat(timespec="seconds")
                if hl.lineup(m) is None:
                    misses[ko] += 1
                    pending += 1
            elif now_utc < ko:
                pending += 1
        json.dump(hl.meta, open(HL_META, "w", encoding="utf-8"))
        got = sum(1 for m in ms if os.path.exists(os.path.join(HL_DIR, f"lineup_{m['id']}.json")))
        log(f"   today's line-ups saved: {got} of {len(ms)} games")

    # 2) back-fill recent past line-ups, keeping enough requests for today's line-ups
    reserve = pending * 2 + 3
    cap = 45
    season_start = datetime.date(season_start_year(), 7, 1)
    dates = set()
    for lg in LEAGUES:
        code = f"{season_start_year() % 100:02d}{(season_start_year() + 1) % 100:02d}"
        p = os.path.join(RAW, f"results_{code}_{lg}.csv")
        if os.path.exists(p):
            for r in csv.DictReader(open(p, encoding="utf-8-sig", errors="replace")):
                try:
                    dd = datetime.datetime.strptime(r["Date"], "%d/%m/%Y").date()
                except (KeyError, ValueError):
                    continue
                if season_start <= dd < today_utc:
                    dates.add(dd)
    added = 0
    for dd in sorted(dates, reverse=True):
        if hl.remaining - reserve <= 1 or hl.used_this_run >= cap:
            break
        # a list saved before that day was over still says 'not started', so fetch it once more
        day_over = datetime.datetime.combine(dd + datetime.timedelta(days=1), datetime.time(0))
        ms = hl.matches_on(dd.isoformat(), (now_utc - day_over).total_seconds() / 3600)
        if ms is None:
            break
        for m in ms:
            if hl.remaining - reserve <= 1 or hl.used_this_run >= cap:
                break
            if "finished" not in m["state"].lower():
                continue
            if not os.path.exists(os.path.join(HL_DIR, f"lineup_{m['id']}.json")):
                if hl.lineup(m):
                    added += 1
    stored = len(glob.glob(os.path.join(HL_DIR, "lineup_*.json")))
    log(f"   line-up history: {stored} matches stored (+{added} this run); "
        f"Highlightly requests left today: {hl.remaining}")


def main():
    log("Downloading football data ...")
    steps = [("results", fetch_results), ("fixtures and odds", fetch_fixtures),
             ("managers", fetch_managers), ("Premier League injuries", fetch_fpl),
             ("optional odds API", fetch_odds_api), ("line-ups (Highlightly)", fetch_lineups)]
    for label, fn in steps:
        log(" -", label)
        try:
            fn()
        except Exception as e:  # one failing source should not stop the others
            log("   FAILED:", label, "-", e)
    log("Download finished.")


if __name__ == "__main__":
    main()
