"""
model.py - turns the downloaded data into estimates for the next 7 days' games and
writes data/football.js, which football.html reads.

Run by refresh.bat after fetch_data.py (or:  py model.py).  Standard library only.

How it works, in short (football_method.html explains it in plain English):
  1. Replay every league match since 2014-15 in date order, keeping an Elo-style
     strength rating for each team and recording, BEFORE each match, a handful of
     "features": strength gap, recent expected-goals form, home/away form, rest days,
     travel, head-to-head, promoted/relegated, and late-season "nothing to play for".
  2. Fit an ordered-logistic model (home win / draw / away win) to those features on
     2016-17 to 2022-23, then test it, untouched, on 2023-24 onwards.
  3. Blend the model with the bookmakers' margin-free probabilities.  Back-testing finds
     the bookmakers are more accurate than our model, so by default our model gets only a
     10% say (you can change it on the page); the accuracy cost of each setting is reported.
  4. For the coming games, add two adjustments the history can't test (manager changes
     and player absences) at deliberately modest, stated sizes.
"""
import csv, datetime, glob, json, math, os, re, sys
from collections import defaultdict, deque
from teams import COORDS, distance_km, to_fd

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "data_raw")
OUT = os.path.join(HERE, "data")
os.makedirs(OUT, exist_ok=True)
LEAGUES = ["E0", "E1", "E2", "E3"]
LEAGUE_NAMES = {"E0": "Premier League", "E1": "Championship", "E2": "League One", "E3": "League Two"}
BASE = {"E0": 1600, "E1": 1400, "E2": 1200, "E3": 1000}   # rating level of an average team
GAMES = {"E0": 38, "E1": 46, "E2": 46, "E3": 46}
# places that matter late in the season: (top places with something to chase, bottom places that go down)
ZONES = {"E0": (6, 3), "E1": (6, 3), "E2": (6, 4), "E3": (7, 2)}
K = 20
HFA_ELO = 55
FIRST_TRAIN = 2016          # 2014-15 and 2015-16 only warm up the ratings
MAX_TRAIN_SEASONS = 12      # use at most the 12 most recent seasons, so old football fades out
TEST_SEASONS = 3            # the 3 most recent completed seasons (plus this one so far) are the test


def windows(current):
    """Season windows that move forward automatically every summer.
    test:  the last TEST_SEASONS completed seasons + the current season so far (never used to fit)
    train: the seasons before that  (fit used only to measure accuracy honestly)
    prod:  every completed season up to now (the fit actually used for the coming games)"""
    test_from = current - TEST_SEASONS
    train = range(max(FIRST_TRAIN, test_from - MAX_TRAIN_SEASONS), test_from)
    prod = range(max(FIRST_TRAIN, current - MAX_TRAIN_SEASONS), current)
    return train, test_from, prod

FEATURES = [
    ("elo", "Team strength (Elo rating gap)"),
    ("xg", "Recent form: expected-goals difference, last 6 games"),
    ("venue", "Home form at home vs away form away, last 5 each"),
    ("rest", "Rest days since last league game"),
    ("travel", "Distance the away side travels"),
    ("h2h", "Head-to-head, recent meetings"),
    ("promo", "Newly promoted / relegated side, early season"),
    ("settled", "Late season: nothing left to play for"),
]
RIDGE = {"h2h": 8.0}           # extra shrinkage = "lightly weighted"
DEFAULT_RIDGE = 0.5


def log(*a):
    print(*a, flush=True)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def pdate(s):
    for f in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.datetime.strptime(s.strip(), f).date()
        except ValueError:
            pass
    return None


def season_of(d):
    return d.year if d.month >= 7 else d.year - 1


def fair_probs(oh, od, oa):
    """Remove the bookmaker margin with the 'power' method: raise each implied probability
    (1/odds) to the same power k so the three add up to exactly 1.  Compared with simple
    scaling, this takes a little more margin off long shots, where bookmakers put more of
    it (it tested slightly more accurate on past seasons)."""
    if not (oh and od and oa) or min(oh, od, oa) <= 1.0:
        return None, None
    inv = [1 / oh, 1 / od, 1 / oa]
    lo, hi = 0.5, 3.0
    for _ in range(60):
        k = (lo + hi) / 2
        if sum(v ** k for v in inv) > 1:
            lo = k
        else:
            hi = k
    p = [v ** k for v in inv]
    t = sum(p)
    return [v / t for v in p], sum(inv) - 1


# ---------------------------------------------------------------- load results
def load_results():
    rows = []
    for path in glob.glob(os.path.join(RAW, "results_*_E?.csv")):
        lg = path[-6:-4]
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for r in csv.DictReader(f):
                d = pdate(r.get("Date") or "")
                hg, ag = num(r.get("FTHG")), num(r.get("FTAG"))
                if not d or hg is None or ag is None or not r.get("HomeTeam"):
                    continue
                g = lambda *ks: next((num(r.get(k)) for k in ks if num(r.get(k))), None)
                rows.append({
                    "lg": lg, "date": d, "time": (r.get("Time") or "15:00"), "season": season_of(d),
                    "home": r["HomeTeam"].strip(), "away": r["AwayTeam"].strip(),
                    "hg": int(hg), "ag": int(ag),
                    "hs": num(r.get("HS")), "as": num(r.get("AS")),
                    "hst": num(r.get("HST")), "ast": num(r.get("AST")),
                    "hxg": num(r.get("HxG")), "axg": num(r.get("AxG")),
                    "o": [g("AvgH", "BbAvH"), g("AvgD", "BbAvD"), g("AvgA", "BbAvA")],
                    "oc": [g("AvgCH"), g("AvgCD"), g("AvgCA")],
                })
    rows.sort(key=lambda r: (r["date"], r["time"], r["lg"], r["home"]))
    return rows


def fill_missing_results(rows, today):
    """football-data.co.uk can be several days behind.  Until it catches up, take the final scores
    of games played before today from the fixture list, so ratings, recent results and league
    positions are current.  Those rows have no shots, xG or odds, so expected-goals form waits for
    the full result, which replaces the filled-in one as soon as it is downloaded.
    Returns the rows to add."""
    if not rows:
        return []
    cur = max(r["season"] for r in rows)
    have = {(r["lg"], r["home"], r["away"]) for r in rows if r["season"] == cur}   # each pairing is played once a season
    out = []
    for lg in LEAGUES:
        p = os.path.join(RAW, f"fixtures_{lg}.json")
        if not os.path.exists(p):
            continue
        teams = sorted({t for l, h, a in have if l == lg for t in (h, a)})
        for m in json.load(open(p, encoding="utf-8")):
            hg, ag = num(m.get("HomeTeamScore")), num(m.get("AwayTeamScore"))
            if hg is None or ag is None:
                continue
            try:
                t = uk_time(datetime.datetime.strptime(m["DateUtc"][:16], "%Y-%m-%d %H:%M"))
            except (KeyError, TypeError, ValueError):
                continue
            h, a = to_fd(m["HomeTeam"], teams), to_fd(m["AwayTeam"], teams)
            if not h or not a or t.date() >= today or season_of(t.date()) != cur or (lg, h, a) in have:
                continue
            have.add((lg, h, a))
            out.append({"lg": lg, "date": t.date(), "time": t.strftime("%H:%M"), "season": cur,
                        "home": h, "away": a, "hg": int(hg), "ag": int(ag),
                        "hs": None, "as": None, "hst": None, "ast": None, "hxg": None, "axg": None,
                        "o": [None] * 3, "oc": [None] * 3, "filled": True})
    return out


def fit_xg_proxy(rows):
    """Where real xG is missing (all seasons before 2026-27), estimate it from shots:
    xG ~ a * shots on target + b * other shots, fitted on matches that have both."""
    sxx = sxy = syy = sx = sy = 0.0
    for r in rows:
        for xg, s, st in ((r["hxg"], r["hs"], r["hst"]), (r["axg"], r["as"], r["ast"])):
            if xg is None or s is None or st is None:
                continue
            a, b = st, max(s - st, 0)
            sxx += a * a; sxy += a * b; syy += b * b; sx += a * xg; sy += b * xg
    det = sxx * syy - sxy * sxy
    if det <= 0:
        return 0.30, 0.04
    return (sx * syy - sy * sxy) / det, (sy * sxx - sx * sxy) / det


# ---------------------------------------------------------------- replay history
class State:
    def __init__(self, proxy):
        self.proxy = proxy
        self.elo = {}
        self.team_lg = {}                     # league the team played in last
        self.prev_lg = {}                     # league the team was in the season before
        self.last_date = {}
        self.xg_hist = defaultdict(lambda: deque(maxlen=6))
        self.home_pts = defaultdict(lambda: deque(maxlen=5))
        self.away_pts = defaultdict(lambda: deque(maxlen=5))
        self.results = defaultdict(lambda: deque(maxlen=6))   # W/D/L strings for display
        self.h2h = defaultdict(list)          # frozenset(teams) -> [(date, home, gd_home)]
        self.table = defaultdict(lambda: {"pts": 0, "p": 0, "gd": 0, "gf": 0})
        self.season = None
        self.season_teams = {}

    def xg_of(self, xg, s, st):
        if xg is not None:
            return xg
        if s is None or st is None:
            return None
        return self.proxy[0] * st + self.proxy[1] * max(s - st, 0)

    def new_season(self, season, league_teams):
        """Carry ratings across seasons: shrink 20% toward the league average, put
        promoted/relegated teams into the new league, then re-centre every league."""
        for lg, teams in league_teams.items():
            for t in teams:
                old_lg = self.team_lg.get(t)
                self.prev_lg[t] = old_lg
                if t not in self.elo:
                    self.elo[t] = BASE[lg] - 60 if season > 2014 else BASE[lg]
                else:
                    rel = self.elo[t] - BASE[old_lg]
                    self.elo[t] = BASE[old_lg] + 0.8 * rel     # stays on the old scale for now
                self.team_lg[t] = lg
            mean = sum(self.elo[t] for t in teams) / len(teams)
            for t in teams:
                self.elo[t] += BASE[lg] - mean
        self.season = season
        self.season_teams = league_teams
        self.table.clear()

    def settled(self, team, lg):
        """1 if, with under 10 games left, the team can't realistically reach the top places
        nor fall into the bottom places (a gap bigger than 3 points per game left)."""
        tm = self.table[team]
        left = GAMES[lg] - tm["p"]
        if left > 10 or left <= 0:
            return 0.0
        teams = self.season_teams.get(lg, [])
        if len(teams) < 10:
            return 0.0
        order = sorted(teams, key=lambda t: (-self.table[t]["pts"], -self.table[t]["gd"]))
        top, bottom = ZONES[lg]
        chase_pts = self.table[order[top - 1]]["pts"]
        safe_line = self.table[order[len(order) - bottom]]["pts"]
        if order.index(team) < top or order.index(team) >= len(order) - bottom:
            return 0.0
        if tm["pts"] + 3 * left < chase_pts + 3 and tm["pts"] > safe_line + 3 * left:
            return 1.0
        return 0.0

    def features(self, lg, home, away, date):
        eh, ea = self.elo.get(home, BASE[lg] - 60), self.elo.get(away, BASE[lg] - 60)
        f = {"elo": (eh - ea) / 100.0}
        def xgf(t):
            h = self.xg_hist[t]
            return sum(h) / len(h) if h else 0.0
        f["xg"] = xgf(home) - xgf(away)
        hp, ap = self.home_pts[home], self.away_pts[away]
        f["venue"] = (sum(hp) / len(hp) if hp else 1.4) - (sum(ap) / len(ap) if ap else 1.1)
        def rest(t):
            d = self.last_date.get(t)
            return 10 if d is None else max(2, min(10, (date - d).days))
        rh, ra = rest(home), rest(away)
        f["rest"] = (rh - ra) / 3.0
        km = distance_km(home, away)
        f["travel"] = (km or 150.0) / 200.0
        meets = [m for m in self.h2h[frozenset((home, away))] if (date - m[0]).days < 4 * 365][-4:]
        if meets:
            gd = sum(m[2] if m[1] == home else -m[2] for m in meets) / len(meets)
            f["h2h"] = gd * len(meets) / (len(meets) + 2)
        else:
            f["h2h"] = 0.0
        def promo(t):
            p = self.table[t]["p"]
            early = max(0.0, 1 - p / 19.0)
            old, now = self.prev_lg.get(t), self.team_lg.get(t)
            if old is None or now is None or old == now:
                return 0.0
            return early if int(old[1]) > int(now[1]) else -early   # +early = promoted
        f["promo"] = promo(home) - promo(away)
        f["settled"] = self.settled(home, lg) - self.settled(away, lg)
        info = {"elo_h": round(eh), "elo_a": round(ea), "rest_h": rh, "rest_a": ra,
                "km": round(km) if km else None,
                "h2h_n": len(meets), "form_h": "".join(self.results[home]),
                "form_a": "".join(self.results[away]),
                "xg_h": round(xgf(home), 2), "xg_a": round(xgf(away), 2),
                "home_ppg": round(sum(hp) / len(hp), 2) if hp else None,
                "away_ppg": round(sum(ap) / len(ap), 2) if ap else None,
                "promo_h": promo(home), "promo_a": promo(away),
                "settled_h": self.settled(home, lg), "settled_a": self.settled(away, lg)}
        return f, info

    def update(self, r):
        lg, h, a = r["lg"], r["home"], r["away"]
        eh, ea = self.elo.get(h, BASE[lg] - 60), self.elo.get(a, BASE[lg] - 60)
        exp = 1 / (1 + 10 ** (-(eh + HFA_ELO - ea) / 400))
        gd = r["hg"] - r["ag"]
        s = 1.0 if gd > 0 else 0.5 if gd == 0 else 0.0
        mult = 1 if abs(gd) <= 1 else 1.5 if abs(gd) == 2 else (11 + abs(gd)) / 8
        delta = K * mult * (s - exp)
        self.elo[h], self.elo[a] = eh + delta, ea - delta
        xh = self.xg_of(r["hxg"], r["hs"], r["hst"])
        xa = self.xg_of(r["axg"], r["as"], r["ast"])
        if xh is not None and xa is not None:
            self.xg_hist[h].append(xh - xa)
            self.xg_hist[a].append(xa - xh)
        ph = 3 if gd > 0 else 1 if gd == 0 else 0
        pa = 3 if gd < 0 else 1 if gd == 0 else 0
        self.home_pts[h].append(ph)
        self.away_pts[a].append(pa)
        self.results[h].append("WDL"[[3, 1, 0].index(ph)])
        self.results[a].append("WDL"[[3, 1, 0].index(pa)])
        self.last_date[h] = self.last_date[a] = r["date"]
        self.h2h[frozenset((h, a))].append((r["date"], h, gd))
        for t, p, g in ((h, ph, gd), (a, pa, -gd)):
            tb = self.table[t]
            tb["pts"] += p; tb["p"] += 1; tb["gd"] += g


def replay(rows, proxy):
    st = State(proxy)
    by_season = defaultdict(lambda: defaultdict(set))
    for r in rows:
        by_season[r["season"]][r["lg"]].update((r["home"], r["away"]))
    out = []
    for r in rows:
        if r["season"] != st.season:
            st.new_season(r["season"], {lg: sorted(t) for lg, t in by_season[r["season"]].items()})
        f, _ = st.features(r["lg"], r["home"], r["away"], r["date"])
        y = 2 if r["hg"] > r["ag"] else 1 if r["hg"] == r["ag"] else 0
        out.append({"r": r, "f": f, "y": y})
        st.update(r)
    return st, out


# ---------------------------------------------------------------- ordered logit
def sig(z):
    if z >= 0:
        return 1 / (1 + math.exp(-z))
    e = math.exp(z)
    return e / (1 + e)


def probs(eta, c1, c2):
    a, b = sig(c1 - eta), sig(c2 - eta)
    return [a, max(b - a, 1e-9), 1 - b]          # away, draw, home


def solve(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda i: abs(M[i][c]))
        M[c], M[p] = M[p], M[c]
        if abs(M[c][c]) < 1e-12:
            return None
        for i in range(n):
            if i != c:
                k = M[i][c] / M[c][c]
                for j in range(c, n + 1):
                    M[i][j] -= k * M[c][j]
    return [M[i][n] / M[i][i] for i in range(n)]


def invert(A):
    n = len(A)
    cols = []
    for j in range(n):
        e = [0.0] * n; e[j] = 1.0
        cols.append(solve(A, e))
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def fit_ordered_logit(data, names):
    """Maximum likelihood with a small ridge penalty.  Parameters: one weight per
    feature, then the two cut-points.  Uses Newton steps with the outer-product
    Hessian, which is plenty for ~20,000 matches and 10 parameters."""
    p = len(names)
    theta = [0.0] * p + [-0.6, 0.6]
    pen = [RIDGE.get(n, DEFAULT_RIDGE) for n in names] + [0.0, 0.0]

    def loglik(th):
        ll = 0.0
        for d in data:
            eta = sum(th[k] * d["x"][k] for k in range(p))
            ll += math.log(max(probs(eta, th[p], th[p + 1])[d["y"]], 1e-12))
        return ll - 0.5 * sum(pen[k] * th[k] ** 2 for k in range(p + 2))

    cur = loglik(theta)
    H = None
    for it in range(40):
        G = [0.0] * (p + 2)
        H = [[0.0] * (p + 2) for _ in range(p + 2)]
        for d in data:
            x, y = d["x"], d["y"]
            eta = sum(theta[k] * x[k] for k in range(p))
            a, b = sig(theta[p] - eta), sig(theta[p + 1] - eta)
            if y == 0:
                dc1, dc2, deta = 1 - a, 0.0, -(1 - a)
            elif y == 2:
                dc1, dc2, deta = 0.0, -b, b
            else:
                pdr = max(b - a, 1e-9)
                dc1, dc2 = -a * (1 - a) / pdr, b * (1 - b) / pdr
                deta = (a * (1 - a) - b * (1 - b)) / pdr
            g = [deta * x[k] for k in range(p)] + [dc1, dc2]
            for i in range(p + 2):
                G[i] += g[i]
                gi = g[i]
                Hi = H[i]
                for j in range(i, p + 2):
                    Hi[j] += gi * g[j]
        for i in range(p + 2):
            G[i] -= pen[i] * theta[i]
            H[i][i] += pen[i]
            for j in range(i):
                H[i][j] = H[j][i]
        step = solve(H, G)
        if step is None:
            break
        t, new, cand = 1.0, None, None
        while t > 1e-3:
            c = [theta[i] + t * step[i] for i in range(p + 2)]
            if c[p] < c[p + 1]:
                v = loglik(c)
                if v >= cur - 1e-9:
                    new, cand = v, c
                    break
            t /= 2
        if cand is None:
            break
        improvement = new - cur
        theta, cur = cand, new
        if improvement < 1e-4:
            break
    cov = invert(H) if H else None
    se = [math.sqrt(max(cov[i][i], 0)) for i in range(p + 2)] if cov else [None] * (p + 2)
    return theta, se, cur


# ---------------------------------------------------------------- blending + scoring
DEFAULT_MODEL_WEIGHT = 0.10    # the page lets you change this


def blend(pm, pk, wm, wk=None):
    """Logarithmic pooling: combine the model (pm) and the market (pk).
    wm = say given to our model, wk = say given to the market (default 1 - wm)."""
    if wk is None:
        wk = 1 - wm
    if pk is None:
        return pm
    lg = [wm * math.log(max(a, 1e-9)) + wk * math.log(max(b, 1e-9)) for a, b in zip(pm, pk)]
    mx = max(lg)
    e = [math.exp(v - mx) for v in lg]
    s = sum(e)
    return [v / s for v in e]


def scores(pairs):
    """pairs: list of (probabilities [away, draw, home], outcome index)."""
    n = len(pairs)
    if not n:
        return None
    ll = -sum(math.log(max(p[y], 1e-12)) for p, y in pairs) / n
    br = sum(sum((p[k] - (1 if k == y else 0)) ** 2 for k in range(3)) for p, y in pairs) / n
    return {"n": n, "logloss": round(ll, 4), "brier": round(br, 4)}


def market_ad(odds):
    """football-data odds are [home, draw, away]; the model works in [away, draw, home]."""
    fp, margin = fair_probs(*odds) if all(odds) else (None, None)
    return ([fp[2], fp[1], fp[0]], margin) if fp else (None, None)


def fit_and_test(samples):
    names = [n for n, _ in FEATURES]
    current = max(s["r"]["season"] for s in samples)
    TRAIN, TEST_FROM, PROD = windows(current)
    for s in samples:
        s["x"] = [s["f"][n] for n in names]
    train = [s for s in samples if s["r"]["season"] in TRAIN]
    test = [s for s in samples if s["r"]["season"] >= TEST_FROM]
    log(f"   fitting on {len(train)} matches ({TRAIN[0]}-{TRAIN[-1] + 1}), testing on {len(test)}")
    theta, se, ll = fit_ordered_logit(train, names)
    p = len(names)

    def model_p(s):
        return probs(sum(theta[k] * s["x"][k] for k in range(p)), theta[p], theta[p + 1])

    # Which say for our model fits the TRAINING seasons best?  (Reported, not forced on you.)
    tr = [(model_p(s), market_ad(s["r"]["o"])[0], s["y"]) for s in train]
    tr = [t for t in tr if t[1]]
    best = min((sum(-math.log(blend(a, b, w)[y]) for a, b, y in tr) / len(tr), w)
               for w in [i / 100 for i in range(0, 51)])
    best_w = best[1]
    wm, wk = DEFAULT_MODEL_WEIGHT, 1 - DEFAULT_MODEL_WEIGHT
    log(f"   best-fitting say for our model on training seasons: {best_w:.2f}; default used: {wm}")

    # baseline = training-set outcome frequencies per league
    freq = defaultdict(lambda: [0, 0, 0])
    for s in train:
        freq[s["r"]["lg"]][s["y"]] += 1
    base = {lg: [c / sum(v) for c in v] for lg, v in freq.items()}

    def evaluate(subset):
        rows = {"baseline": [], "model": [], "market": [], "blend": [], "closing": []}
        for s in subset:
            mk = market_ad(s["r"]["o"])[0]
            cl = market_ad(s["r"]["oc"])[0]
            if not mk:
                continue
            mp = model_p(s)
            rows["baseline"].append((base[s["r"]["lg"]], s["y"]))
            rows["model"].append((mp, s["y"]))
            rows["market"].append((mk, s["y"]))
            rows["blend"].append((blend(mp, mk, wm, wk), s["y"]))
            if cl:
                rows["closing"].append((cl, s["y"]))
        return {k: scores(v) for k, v in rows.items()}

    results = {"all": evaluate(test)}
    for lg in LEAGUES:
        results[lg] = evaluate([s for s in test if s["r"]["lg"] == lg])
    by_season = {}
    for yr in sorted({s["r"]["season"] for s in test}):
        by_season[f"{yr}-{(yr + 1) % 100:02d}"] = evaluate([s for s in test if s["r"]["season"] == yr])

    # For each possible "say" for our model: accuracy on the test seasons, and whether the
    # "value" flags picked out outcomes that happened more often than the market expected.
    # The return figure is per 1 unit at the AVERAGE bookmaker odds, purely as a test.
    tested = []
    for s in test:
        mk = market_ad(s["r"]["o"])[0]
        if mk:
            tested.append((model_p(s), mk, s["y"], [s["r"]["o"][2], s["r"]["o"][1], s["r"]["o"][0]]))
    every_ret = sum(o[y] for _, _, y, o in tested) / len(tested)
    weights_table = []
    for w in (0.0, 0.05, 0.10, 0.20, 0.30, 0.50, 1.0):
        pairs, row = [], {"w": w}
        for thr in (0.005, 0.01, 0.02, 0.05):
            n = ret = hits = exp = 0
            for mp, mk, y, od in tested:
                bp = blend(mp, mk, w)
                for k in range(3):
                    if bp[k] - mk[k] > thr:
                        n += 1; ret += od[k] if y == k else 0; hits += 1 if y == k else 0; exp += mk[k]
            row[f"flags_{thr * 100:g}"] = n
            row[f"return_{thr * 100:g}"] = round(ret / n, 4) if n else None
            row[f"hit_{thr * 100:g}"] = round(hits / n, 4) if n else None
            row[f"mkt_expected_{thr * 100:g}"] = round(exp / n, 4) if n else None
        sc = scores([(blend(mp, mk, w), y) for mp, mk, y, _ in tested])
        row.update(sc)
        weights_table.append(row)
    flag_check = {"all_return_per_unit": round(every_ret / 3, 4), "weights": weights_table,
                  "best_fit_weight": best_w}

    # calibration of the blend on the test set (home-win probability bands)
    bands = defaultdict(lambda: [0, 0.0, 0])
    for s in test:
        mk = market_ad(s["r"]["o"])[0]
        if not mk:
            continue
        bp = blend(model_p(s), mk, wm, wk)
        for k in range(3):
            b = min(int(bp[k] * 10), 9)
            bands[b][0] += 1; bands[b][1] += bp[k]; bands[b][2] += 1 if s["y"] == k else 0
    calib = [{"band": f"{b * 10}-{b * 10 + 10}%", "n": v[0], "predicted": round(v[1] / v[0], 3),
              "happened": round(v[2] / v[0], 3)} for b, v in sorted(bands.items()) if v[0] >= 30]

    # Now refit on ALL completed seasons (including the test ones) for the coming games' estimates:
    # more, and more recent, data.  The accuracy figures above stay honest because they come
    # from the fit that never saw the test seasons.
    prod = [s for s in samples if s["r"]["season"] in PROD]
    log(f"   refitting on all {len(prod)} matches from {PROD[0]}-{PROD[-1] + 1} for this week's estimates")
    theta_p, se_p, _ = fit_ordered_logit(prod, names)
    coefs = [{"key": n, "label": lbl, "weight": round(theta_p[i], 4),
              "se": round(se_p[i], 4) if se_p[i] is not None else None,
              "weight_test_fit": round(theta[i], 4)}
             for i, (n, lbl) in enumerate(FEATURES)]
    return {
        "theta": theta_p, "theta_test_fit": theta, "names": names, "wm": wm, "wk": wk, "coefs": coefs,
        "cuts": [round(theta_p[p], 4), round(theta_p[p + 1], 4)],
        "current_season": current, "n_prod": len(prod),
        "prod_seasons": f"{PROD[0]}-{(PROD[0] + 1) % 100:02d} to {PROD[-1]}-{(PROD[-1] + 1) % 100:02d}",
        "train_seasons": f"{TRAIN[0]}-{(TRAIN[0] + 1) % 100:02d} to {TRAIN[-1]}-{(TRAIN[-1] + 1) % 100:02d}",
        "test_from": f"{TEST_FROM}-{(TEST_FROM + 1) % 100:02d}",
        "n_train": len(train), "results": results, "by_season": by_season,
        "flag_check": flag_check, "calibration": calib,
        "fitted": datetime.date.today().isoformat(),
    }


# ---------------------------------------------------------------- the coming week's fixtures
def uk_time(dt_utc):
    """Convert UTC to UK clock time (BST from the last Sunday of March to the last Sunday of October)."""
    y = dt_utc.year
    def last_sunday(m):
        d = datetime.date(y, m, 31)
        return d - datetime.timedelta(days=(d.weekday() + 1) % 7)
    start = datetime.datetime.combine(last_sunday(3), datetime.time(1))
    end = datetime.datetime.combine(last_sunday(10), datetime.time(1))
    return dt_utc + datetime.timedelta(hours=1 if start <= dt_utc < end else 0)


DAYS_AHEAD = 7        # the page covers today and the 6 days after it


def load_fixtures(first, last, known):
    """League games from `first` to `last` (UK dates), names we couldn't match, and each team's
    other league dates this season (games played, or still to come) for working out rest days."""
    out, unmatched, dates = [], [], defaultdict(set)
    for lg in LEAGUES:
        p = os.path.join(RAW, f"fixtures_{lg}.json")
        if not os.path.exists(p):
            continue
        for m in json.load(open(p, encoding="utf-8")):
            try:
                utc = datetime.datetime.strptime(m["DateUtc"][:16], "%Y-%m-%d %H:%M")
            except Exception:
                continue
            t = uk_time(utc)
            h, a = to_fd(m["HomeTeam"], known[lg]), to_fd(m["AwayTeam"], known[lg])
            if h and a and (t.date() >= first or m.get("HomeTeamScore") is not None):
                dates[h].add(t.date()); dates[a].add(t.date())
            if not first <= t.date() <= last:
                continue
            if not h or not a:
                unmatched.append(f'{m["HomeTeam"]} v {m["AwayTeam"]}')
                continue
            out.append({"lg": lg, "home": h, "away": a, "date": t.date(), "ko": t.strftime("%H:%M"),
                        "ko_utc": utc.strftime("%Y-%m-%dT%H:%M:00Z"), "venue": m.get("Location") or ""})
    return out, unmatched, dates


def features_on(st, lg, home, away, day, team_dates):
    """st.features for a coming game, but counting rest from the team's last league game BEFORE that
    day, including games between now and then (e.g. Tuesday's, when looking at Saturday)."""
    saved = {t: st.last_date.get(t) for t in (home, away)}
    try:
        for t in (home, away):
            before = [d for d in team_dates.get(t, ()) if d < day] + ([saved[t]] if saved[t] else [])
            if before:
                st.last_date[t] = max(before)
        return st.features(lg, home, away, day)
    finally:
        for t, d in saved.items():
            if d is None:
                st.last_date.pop(t, None)
            else:
                st.last_date[t] = d


def load_market(first, last, known):
    """Bookmaker odds for upcoming games from football-data.co.uk's fixtures.csv
    (and, only if you added a key, The Odds API)."""
    odds = {}
    p = os.path.join(RAW, "odds_fixtures.csv")
    if os.path.exists(p):
        for r in csv.DictReader(open(p, encoding="utf-8-sig", errors="replace")):
            d = pdate(r.get("Date") or "")
            if r.get("Div") not in LEAGUES or not d or not first <= d <= last:
                continue
            key = (r["Div"], r["HomeTeam"].strip(), r["AwayTeam"].strip())
            avg = [num(r.get("AvgH")), num(r.get("AvgD")), num(r.get("AvgA"))]
            if not all(avg):
                continue
            odds[key] = {"avg": avg, "best": [num(r.get("MaxH")), num(r.get("MaxD")), num(r.get("MaxA"))],
                         "b365": [num(r.get("B365H")), num(r.get("B365D")), num(r.get("B365A"))],
                         "source": "football-data.co.uk: average of the bookmakers it tracks, snapshot taken a day or so before the games", "asof": ""}
    p = os.path.join(RAW, "odds_api.json")
    if os.path.exists(p):
        raw = json.load(open(p, encoding="utf-8"))
        raw.pop("_fetched", None)
        # betting exchanges (people betting against each other) price differently from
        # bookmakers, so they are left out of the bookmakers' average
        exchanges = {"betfair_ex_uk", "matchbook", "smarkets", "betdaq"}
        for lg, events in raw.items():
            if lg not in known:
                continue
            for ev in events:
                h, a = to_fd(ev.get("home_team"), known[lg]), to_fd(ev.get("away_team"), known[lg])
                if not h or not a:
                    continue
                prices, names, latest = defaultdict(list), [], ""
                for bk in ev.get("bookmakers", []):
                    if bk.get("key") in exchanges:
                        continue
                    for mk in bk.get("markets", []):
                        if mk.get("key") == "h2h":
                            got = {}
                            for o in mk["outcomes"]:
                                nm = "Draw" if o["name"] == "Draw" else to_fd(o["name"], known[lg])
                                got[nm] = o["price"]
                            if got.get(h) and got.get(a) and got.get("Draw"):
                                for k2 in (h, "Draw", a):
                                    prices[k2].append(got[k2])
                                names.append(bk.get("title", bk.get("key")))
                                latest = max(latest, mk.get("last_update") or bk.get("last_update") or "")
                if len(names) >= 3:
                    av = [sum(v) / len(v) for v in (prices[h], prices["Draw"], prices[a])]
                    asof = ""
                    if latest:
                        try:
                            asof = uk_time(datetime.datetime.strptime(latest[:16], "%Y-%m-%dT%H:%M")).strftime("%a %d %b, %H:%M")
                        except ValueError:
                            pass
                    # newer than football-data.co.uk's snapshot, so it takes priority
                    odds[(lg, h, a)] = {"avg": av, "best": [max(prices[h]), max(prices["Draw"]), max(prices[a])],
                                        "b365": [None] * 3, "n_books": len(names), "asof": asof,
                                        "source": f"The Odds API: average of {len(names)} UK bookmakers"
                                                  + (f", prices as of {asof}" if asof else "")}
    return odds


# ---------------------------------------------------------------- managers
def parse_wiki_date(s):
    s = re.sub(r"\[.*?\]", "", s or "").strip()
    for f in ("%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def load_managers(known, today):
    """Latest appointment per team from Wikipedia's 'Managerial changes' tables."""
    info = {}
    for path in sorted(glob.glob(os.path.join(RAW, "wiki_*_E?.json"))):
        lg = path[-7:-5]
        try:
            rows = json.load(open(path, encoding="utf-8"))
        except Exception:
            continue
        allk = set().union(*known.values())
        for r in rows:
            team = to_fd(next((v for k, v in r.items() if k.lower().startswith("team") or k.lower() == "club"), ""), allk)
            inc = next((v for k, v in r.items() if "incoming" in k.lower()), "")
            dt = parse_wiki_date(next((v for k, v in r.items() if "appoint" in k.lower()), ""))
            pos = next((v for k, v in r.items() if "position" in k.lower()), "")
            if not team or not dt or dt > today:
                continue
            if team not in info or dt >= info[team]["date"]:
                info[team] = {"date": dt, "manager": re.sub(r"\[.*?\]", "", inc).strip(),
                              "interim": "interim" in inc.lower() or "caretaker" in inc.lower(),
                              "in_season": "season" not in pos.lower()}
    return info


def manager_adjust(team, info, st, today):
    """New-manager effect.  Research (e.g. on Premier League and Dutch sackings) finds most of
    the 'bounce' is teams recovering from an unlucky run, which the ratings already expect.
    So we add only a small, fading boost: +10 rating points for a permanent in-season
    appointment, fading to 0 over the first 8 league games.  Interim/caretaker: 0."""
    m = info.get(team)
    if not m:
        return 0.0, "No change since at least the start of last season."
    days = (today - m["date"]).days
    name = m["manager"] or "new manager"
    if m["interim"] and "interim" not in name.lower():
        name += " (interim)"
    games = sum(1 for d in st.match_dates.get(team, []) if d >= m["date"])
    if not m["in_season"]:
        return 0.0, f"{name}, appointed {m['date']:%d %b %Y} (pre-season), {days} days in post. No adjustment."
    if m["interim"]:
        return 0.0, f"{name} since {m['date']:%d %b %Y}. No adjustment: interim spells show no reliable effect."
    boost = 10.0 * max(0.0, 1 - games / 8)
    return boost, (f"{name}, appointed {m['date']:%d %b %Y} mid-season, {days} days and {games} league games in post. "
                   f"Small fading 'new manager' boost: +{boost:.0f} rating points.")


# ---------------------------------------------------------------- absences
def load_absences(known):
    """Premier League from the Fantasy Premier League feed; anything else from manual_absences.csv."""
    out = defaultdict(list)
    note = {}
    p = os.path.join(RAW, "fpl_slim.json")
    if os.path.exists(p):
        j = json.load(open(p, encoding="utf-8"))
        gw = max(j.get("gameweeks_played", 1), 1)
        hist = {}
        hp = os.path.join(RAW, "fpl_flag_history.json")
        if os.path.exists(hp):
            hist = json.load(open(hp, encoding="utf-8"))
        today_s = datetime.date.today().isoformat()
        recently_flagged = set()
        for d, names in hist.items():
            if d < today_s:
                recently_flagged.update(names)
        by_team = defaultdict(list)
        for pl in j["players"]:
            t = to_fd(pl["team"], known["E0"])
            if t:
                by_team[t].append(pl)
        for t, pls in by_team.items():
            team_ga = max(sum(x["goals"] + x["assists"] for x in pls), 1)
            for pl in pls:
                share = min(pl["minutes"] / (gw * 90.0), 1.0)
                if share < 0.15:
                    continue          # rarely plays: no meaningful effect
                ga = (pl["goals"] + pl["assists"]) / team_ga
                value = 12.0 * share * (1 + 2 * ga)      # rating points this player is worth
                key = pl["full"] + "|" + (pl["team"] or "")
                chance = pl["chance"]
                # FPL status: a = available, d = doubtful, i = injured, s = suspended,
                # u = left the club / unavailable for the season, n = ineligible (e.g. on loan)
                if pl["status"] in ("i", "s") or (pl["status"] == "d" and chance is not None):
                    miss = 1.0 if pl["status"] in ("i", "s") else 1 - chance / 100
                    long_term = False
                    if pl.get("news_added"):
                        try:
                            added = datetime.date.fromisoformat(pl["news_added"][:10])
                            long_term = (datetime.date.today() - added).days > 28
                        except ValueError:
                            pass
                    eff = value * miss * (0.5 if long_term else 1.0)
                    if eff < 0.5:
                        continue
                    out[t].append({"player": pl["name"], "pos": pl["pos"], "type": "out" if miss >= 1 else "doubt",
                                   "points": -round(eff, 1), "share": round(share, 2), "worth": round(value, 1),
                                   "why": (pl["news"] or "flagged") + (" (long-term: half weight, recent results already reflect it)" if long_term else "")})
                elif pl["status"] == "a" and key in recently_flagged:
                    out[t].append({"player": pl["name"], "pos": pl["pos"], "type": "returning",
                                   "points": round(0.5 * value, 1), "share": round(share, 2), "worth": round(value, 1),
                                   "why": "was flagged in the last 5 weeks, now available"})
        note["E0"] = f"Fantasy Premier League feed, fetched {j.get('fetched', '?')}"
    mp = os.path.join(HERE, "manual_absences.csv")
    if os.path.exists(mp):
        allk = set().union(*known.values())
        lines = [l for l in open(mp, encoding="utf-8-sig") if l.strip() and not l.lstrip().startswith("#")]
        for r in csv.DictReader(lines):
            t = to_fd((r.get("team") or "").strip(), allk)
            imp = num(r.get("importance_1_to_10"))
            stt = (r.get("status") or "").strip().lower()
            if not t or imp is None or stt not in ("out", "doubt", "returning"):
                continue
            pts = 2.0 * max(0, min(imp, 10))
            pts = -pts if stt == "out" else -pts / 2 if stt == "doubt" else pts / 2
            out[t].append({"player": r.get("player", "?"), "pos": r.get("position", ""), "type": stt,
                           "points": round(pts, 1), "share": None, "why": "added by you in manual_absences.csv"})
    return out, note


# ---------------------------------------------------------------- confirmed line-ups
def load_lineups(known, today):
    """Line-ups saved by fetch_data.py (Highlightly).  Returns (past line-ups per team,
    confirmed line-ups of today's games: {(team, date): line-up})."""
    import html
    allk = set().union(*known.values())
    hist, confirmed = defaultdict(list), {}
    for f in glob.glob(os.path.join(RAW, "lineups", "lineup_*.json")):
        try:
            rec = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        m = rec["match"]
        day = m["date"][:10]
        for side, key in (("home", "homeTeam"), ("away", "awayTeam")):
            team = to_fd(m[side], known.get(m["lg"], [])) or to_fd(m[side], allk)
            t = rec["lineup"].get(key) or {}
            if not team:
                continue
            def pid(p):
                return str(p["id"]) if p.get("id") else "n:" + p.get("name", "").lower()
            def info(p):
                return (html.unescape(p.get("name", "?")), {"Goalkeeper": "GK", "Defender": "DEF",
                        "Midfielder": "MID", "Forward": "FWD"}.get(p.get("position"), ""))
            xi = {pid(p): info(p) for row in t.get("initialLineup", []) for p in row}
            bench = {pid(p): info(p) for p in t.get("substitutes", [])}
            entry = {"date": day, "xi": xi, "bench": bench, "formation": t.get("formation")}
            if day >= today.isoformat():
                confirmed[(team, day)] = entry
            else:
                hist[team].append(entry)
    for t in hist:
        hist[t].sort(key=lambda e: e["date"])
    return hist, confirmed


def fpl_ga_share(known):
    """Premier League only: each player's share of his team's goals + assists, by surname."""
    out = defaultdict(dict)
    p = os.path.join(RAW, "fpl_slim.json")
    if not os.path.exists(p):
        return out
    by_team = defaultdict(list)
    for pl in json.load(open(p, encoding="utf-8"))["players"]:
        t = to_fd(pl["team"], known["E0"])
        if t:
            by_team[t].append(pl)
    for t, pls in by_team.items():
        tot = max(sum(x["goals"] + x["assists"] for x in pls), 1)
        for x in pls:
            out[t][x["name"].lower()] = (x["goals"] + x["assists"]) / tot
    return out


WOWY_PRIOR_SD = 12.0  # how far a player's true worth typically differs from the starts-based figure (rating points)


WOWY_SEASONS = 3      # with/without check pools a player's games at the same club over this many seasons


def xg_residuals(samples, season):
    """For each team and match this season: expected-goals difference (from football-data.co.uk's
    real xG) minus what the strength gap and home advantage led us to expect.  Positive = the team
    played better than expected that day.  Returns ({(date, team): residual}, slope, spread)."""
    rows = [s for s in samples if season - WOWY_SEASONS < s["r"]["season"] <= season
            and s["r"]["hxg"] is not None and s["r"]["axg"] is not None]
    if len(rows) < 50:
        return {}, None, None
    xs = [s["f"]["elo"] for s in rows]
    ys = [s["r"]["hxg"] - s["r"]["axg"] for s in rows]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    a = my - b * mx
    res = {}
    for s, x, y in zip(rows, xs, ys):
        e = y - (a + b * x)
        d = s["r"]["date"].isoformat()
        res[(d, s["r"]["home"])] = e
        res[(d, s["r"]["away"])] = -e
    sd = math.sqrt(sum(v * v for v in res.values()) / len(res))
    return res, b, sd


def wowy_table(hist, res, slope, sd, season, outcomes=None):
    """'With or without you': for each player, how the team did in games they started versus games
    they didn't, both as actual results (W/D/L) and as expected-goals difference against what the
    opponent and home advantage led us to expect (less affected by luck).
    The xG figure is converted to rating points via the slope (xG difference per 100 rating points),
    with an uncertainty.  Its 'say' in a player's worth uses precision weighting (the standard way to
    combine two estimates): starts-based worth is trusted to within about WOWY_PRIOR_SD points, the
    with/without figure to within its standard error, and each counts in proportion to
    1 / uncertainty squared.  It only gets any say with at least 3 games with and 2 without.
    Every player who has started is listed, so the page can show the evidence as it builds up."""
    out = defaultdict(dict)
    res = res or {}
    outcomes = outcomes or {}
    start = f"{season - WOWY_SEASONS + 1}-07-01"
    for team, games in hist.items():
        games = [g for g in games if g["date"] >= start and ((g["date"], team) in res or (g["date"], team) in outcomes)]
        if not games:
            continue
        players = set().union(*[set(g["xi"]) for g in games])
        for p in players:
            gw = [g for g in games if p in g["xi"]]
            gwo = [g for g in games if p not in g["xi"]]
            rec = lambda gs: [sum(1 for g in gs if outcomes.get((g["date"], team)) == k) for k in "WDL"]
            w = [res[(g["date"], team)] for g in gw if (g["date"], team) in res]
            wo = [res[(g["date"], team)] for g in gwo if (g["date"], team) in res]
            e = {"n_with": len(gw), "n_without": len(gwo), "rec_with": rec(gw), "rec_without": rec(gwo),
                 "with": round(sum(w) / len(w), 2) if w else None,
                 "without": round(sum(wo) / len(wo), 2) if wo else None,
                 "diff_xg": None, "se_xg": None, "pts": 0.0, "se_pts": None, "say": 0.0}
            if w and wo and slope and slope > 0 and sd:
                diff = sum(w) / len(w) - sum(wo) / len(wo)
                se = sd * math.sqrt(1 / len(w) + 1 / len(wo))
                se_pts = se / slope * 100
                e.update(diff_xg=round(diff, 2), se_xg=round(se, 2), pts=diff / slope * 100, se_pts=se_pts)
                if len(w) >= 3 and len(wo) >= 2:
                    e["say"] = WOWY_PRIOR_SD ** 2 / (WOWY_PRIOR_SD ** 2 + se_pts ** 2)
            out[team][p] = e
    return out


# ---------------------------------------------------------------- live record (saved predictions)
JOURNAL = os.path.join(HERE, "data", "history")
SCALE_SHRINK = 400      # games with an adjustment before the evidence gets half its say


def journal_path(day):
    # Saturdays saved before the app covered the whole week keep their old file name
    old = os.path.join(JOURNAL, f"saturday_{day}.json")
    return old if os.path.exists(old) else os.path.join(JOURNAL, f"games_{day}.json")


def journal_save(matches_raw):
    """Keep, for every game, the last estimate we made BEFORE kick-off (never after), with the
    bookmakers' odds at that moment and the raw, unscaled adjustments, so it can be scored later.
    One file per matchday.  Returns how many of the coming games are saved."""
    os.makedirs(JOURNAL, exist_ok=True)
    now = datetime.datetime.now()
    by_day = defaultdict(list)
    for m in matches_raw:
        by_day[m["date"]].append(m)
    total = 0
    for day, ms in by_day.items():
        path = journal_path(day)
        old = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
        changed = 0
        for m in ms:
            if now >= datetime.datetime.strptime(f'{day} {m["ko"]}', "%Y-%m-%d %H:%M"):
                continue                      # kicked off: keep whatever we saved before
            old[f'{m["lg"]}|{m["home"]}|{m["away"]}'] = dict(m, saved=now.strftime("%Y-%m-%d %H:%M"))
            changed += 1
        if changed:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(old, fh, ensure_ascii=False)
            os.replace(tmp, path)
        total += len(old)
    return total


def _ll(p, y):
    return -math.log(max(p[y], 1e-12))


def _br(p, y):
    return sum((p[k] - (1 if k == y else 0)) ** 2 for k in range(3))


def live_record(rows):
    """Score every saved estimate whose result is now known, and estimate from the
    evidence how big the untested adjustments (line-ups, injury news, manager changes) should be."""
    res = {(r["date"].isoformat(), r["home"], r["away"]): r for r in rows}
    games = []
    for path in sorted(glob.glob(os.path.join(JOURNAL, "*_????-??-??.json"))):
        day = path[-15:-5]
        for m in json.load(open(path, encoding="utf-8")).values():
            r = res.get((day, m["home"], m["away"]))
            if r:
                y = 2 if r["hg"] > r["ag"] else 1 if r["hg"] == r["ag"] else 0
                oc = market_ad(r["oc"])[0] if all(r["oc"]) else None
                games.append((dict(m, day=day), y, oc))
    out = {"n": len(games), "first": None, "last": None, "rows": [], "scales": {}}
    if not games:
        return out
    out["first"] = min(m["day"] for m, _, _ in games)
    out["last"] = max(m["day"] for m, _, _ in games)

    def score(label, pick, subset=None):
        g = [(pick(m, oc), y) for m, y, oc in games if (subset is None or subset(m))]
        g = [(p, y) for p, y in g if p]
        if g:
            out["rows"].append({"label": label, "n": len(g),
                                "logloss": round(sum(_ll(p, y) for p, y in g) / len(g), 4),
                                "brier": round(sum(_br(p, y) for p, y in g) / len(g), 4)})
    has_mk = lambda m: m.get("market") is not None
    score("Bookmakers when we saved (margin removed)", lambda m, oc: m.get("market"))
    score("Our model alone", lambda m, oc: m["model"], has_mk)
    score("Final estimate (blend at the weight shown then)", lambda m, oc: m["final"], has_mk)
    score("Our model without the untested adjustments", lambda m, oc: probs(m["eta_base"], m["c1"], m["c2"]), has_mk)
    score("Bookmakers' closing odds (for reference)", lambda m, oc: oc, has_mk)
    score("Games with a confirmed line-up: our model alone", lambda m, oc: m["model"],
          lambda m: has_mk(m) and (m["kind_h"] == "lineup" or m["kind_a"] == "lineup"))
    score("Games with a confirmed line-up: bookmakers", lambda m, oc: m.get("market"),
          lambda m: has_mk(m) and (m["kind_h"] == "lineup" or m["kind_a"] == "lineup"))

    # How big should each adjustment be?  1.0 = as designed; 0 = useless; 2 = twice as big.
    def comp(m, kind):
        if kind == "manager":
            return m["mh"] - m["ma"]
        return (m["ab_h"] if m["kind_h"] == kind else 0) - (m["ab_a"] if m["kind_a"] == kind else 0)
    kinds = {"lineup": "Confirmed line-ups", "news": "Injury and suspension news", "manager": "Manager changes"}
    k = {kk: 1.0 for kk in kinds}
    for _ in range(2):
        for kind in kinds:
            used = [(m, y) for m, y, _ in games if comp(m, kind) != 0]
            if len(used) < 20:
                continue
            def loss(s):
                tot = 0.0
                for m, y in used:
                    eta = m["eta_base"] + m["per_pt"] * sum((s if kk == kind else k[kk]) * comp(m, kk) for kk in kinds)
                    tot += _ll(probs(eta, m["c1"], m["c2"]), y)
                return tot
            k[kind] = min((x / 10 for x in range(0, 31)), key=loss)
    for kind, label in kinds.items():
        n = sum(1 for m, _, _ in games if comp(m, kind) != 0)
        w = n / (n + SCALE_SHRINK)
        used = 1.0 + (k[kind] - 1.0) * w if n >= 20 else 1.0
        out["scales"][kind] = {"label": label, "n": n, "best_fit": round(k[kind], 1) if n >= 20 else None,
                               "say": round(w, 2) if n >= 20 else 0.0, "used": round(used, 2)}
    return out


FORM_GAMES = 6        # the xG-form ingredient looks at the last 6 league games
STRENGTH_GAMES = 20   # the Elo rating has a long memory; about the last 20 games carry most weight
BENCH_SHARE = 0.3     # a player on the bench counts as about 0.3 of a start (they often come on)


def lineup_adjust(team, conf, hist, ga, wowy=None, team_dates=None):
    """Compare a confirmed line-up with the games behind our ratings.

    Our team-strength (Elo) and form (xG) ingredients come from results, so they already include
    whoever played in those games.  For each player:
      value     = 12 rating points x how often they start when available (starts / games in the
                  matchday squad, counting at least 4 so one-off starts don't look important)
                  x (1 + 2 x their share of the team's goals+assists; Premier League only)
                  Games missed through injury don't lower a player's value, because they weren't in the squad.
      baseline  = how much of the time they were in the side behind the ratings:
                  half from the last 6 games (form) and half from the last 20 (strength)
      now       = 1 if starting, 0.3 if on the bench, 0 if not in the squad
      effect    = value x (now - baseline)
    So a regular who played every recent game and is missing costs nearly their full value; one
    who has already missed several games costs less (the results already show the team without
    them); one back after a long absence gets nearly full credit, after a short one only a little."""
    season_start = f"{season_of(datetime.date.today())}-07-01"
    games = [e for e in hist.get(team, []) if e["date"] >= season_start]
    by_date = {e["date"]: e for e in games}
    n = len(games)
    xi, bench = conf["xi"], conf["bench"]
    out = {"confirmed": True, "formation": conf.get("formation"), "n_hist": n,
           "xi": [f"{nm} ({pos})" if pos else nm for nm, pos in xi.values()], "items": []}
    if n < 3:
        out["note"] = (f"Line-up confirmed, but only {n} of this team's earlier line-ups are stored so far, "
                       "too few to tell who is missing. No adjustment.")
        return out

    # the team's actual league games this season (from the results), most recent last
    played = sorted(d for d in (team_dates or {}).get(team, []) if d >= season_start) or sorted(by_date)
    def window(k):
        dates = played[-k:]
        return [by_date[d] for d in dates if d in by_date], len(dates)
    form_g, form_n = window(FORM_GAMES)
    str_g, str_n = window(STRENGTH_GAMES)
    if len(form_g) < 3:
        form_g = games[-FORM_GAMES:]          # not enough stored for the exact games: use the latest stored

    names = {}
    for e in games:
        for pid_, v in list(e["xi"].items()) + list(e["bench"].items()):
            names[pid_] = v
    names.update(bench); names.update(xi)

    def share(p, gs):
        return sum(1 for e in gs if p in e["xi"]) / len(gs) if gs else 0.0

    def value(p, season_rate):
        """Returns (rating points when in the side, explanation of the with/without part)."""
        nm = names.get(p, ("", ""))[0]
        sur = nm.split()[-1].lower() if nm else ""
        g = ga.get(team, {}).get(sur, 0.0)
        base = 12.0 * season_rate * (1 + 2 * g)
        w = (wowy or {}).get(team, {}).get(p)
        if not w or not w["say"]:
            return base, "With/without check: not enough games both with and without them yet."
        used = max(0.0, min(w["pts"], 40.0))
        val = (1 - w["say"]) * base + w["say"] * used
        txt = (f"With/without check: in games they started, the team's xG difference was {w['with']:+.2f} a game "
               f"against expectation ({w['n_with']} games); without them {w['without']:+.2f} ({w['n_without']} games). "
               f"On its own that suggests about {w['pts']:+.0f} rating points, give or take {w['se_pts']:.0f} "
               f"(one standard error), far too uncertain to rely on, so it gets a {w['say'] * 100:.1f}% say: "
               f"worth {base:.1f} from starts alone, {val:.1f} after this check.")
        return val, txt

    total = 0.0
    for p, (nm, pos) in names.items():
        starts_ = sum(1 for e in games if p in e["xi"])
        if starts_ == 0:
            continue                          # never started this season (or a new signing): no history to judge
        apps = sum(1 for e in games if p in e["xi"] or p in e["bench"])
        season_rate = starts_ / max(apps, 4)
        f_sh, s_sh = share(p, form_g), share(p, str_g or form_g)
        baseline = 0.5 * f_sh + 0.5 * s_sh
        now = 1.0 if p in xi else BENCH_SHARE if p in bench else 0.0
        val, wtxt = value(p, season_rate)
        eff = val * (now - baseline)
        total += eff
        if abs(eff) < 0.5:
            continue
        kind = "starting" if now == 1.0 else "on the bench" if p in bench else "not in squad"
        fc = sum(1 for e in form_g if p in e["xi"])
        why = (f"started {fc} of last {len(form_g)}, already in the ratings {baseline * 100:.0f}%; "
               f"worth {val:.1f} ({starts_} starts in {apps} squads)")
        ww = (wowy or {}).get(team, {}).get(p)
        if ww:
            ww = {k: ww[k] for k in ("n_with", "n_without", "rec_with", "rec_without", "diff_xg", "se_xg")} | {"say": round(ww["say"], 3)}
        out["items"].append({"player": nm, "pos": pos, "type": kind, "points": round(eff, 1), "worth": round(val, 1), "wwy": ww,
                             "share": round(season_rate, 2), "basis": "starts", "why": why, "wowy": wtxt})
    # list the 6 biggest changes; the rest are added up as "smaller changes"
    out["items"] = sorted(sorted(out["items"], key=lambda a: -abs(a["points"]))[:6], key=lambda a: a["points"])
    cover = (f"line-ups stored for {len(form_g)} of the last {form_n} games" if team_dates and form_n
             else f"{len(form_g)} recent line-ups stored")
    out["note"] = (f"Line-up confirmed ({conf.get('formation') or 'formation not given'}). Compared with who played in the games "
                   f"behind our ratings ({cover}; {n} this season). "
                   f"Net effect of all changes: {total:+.1f} rating points; the biggest changes are listed after the XI, the rest added together as smaller changes.")
    out["net"] = round(total, 1)
    return out


# ---------------------------------------------------------------- main
def main():
    log("Building estimates ...")
    rows = load_results()
    if not rows:
        log("No results downloaded yet - run fetch_data.py first.")
        sys.exit(1)
    filled = fill_missing_results(rows, datetime.date.today())
    if filled:
        rows = sorted(rows + filled, key=lambda r: (r["date"], r["time"], r["lg"], r["home"]))
        log(f"   {len(filled)} recent results not on football-data.co.uk yet: scores taken from the fixture list")
    proxy = fit_xg_proxy(rows)
    log(f"   {len(rows)} past matches; shot-based xG proxy: {proxy[0]:.3f} per shot on target, {proxy[1]:.3f} per other shot")
    st, samples = replay(rows, proxy)
    st.match_dates = defaultdict(list)
    for r in rows:
        st.match_dates[r["home"]].append(r["date"]); st.match_dates[r["away"]].append(r["date"])

    pfile = os.path.join(OUT, "model_params.json")
    params = None
    if os.path.exists(pfile):
        params = json.load(open(pfile, encoding="utf-8"))
        age = (datetime.date.today() - datetime.date.fromisoformat(params["fitted"])).days
        if (age > 7 or params.get("names") != [n for n, _ in FEATURES] or "--refit" in sys.argv
                or params.get("current_season") != max(r["season"] for r in rows)):
            params = None
    if params is None:
        log("   fitting and back-testing the model (takes a minute or two, once a week) ...")
        params = fit_and_test(samples)
        json.dump(params, open(pfile, "w", encoding="utf-8"), indent=1)
    theta, names, wm, wk = params["theta"], params["names"], params["wm"], params["wk"]
    p = len(names)
    beta = dict(zip(names, theta[:p]))
    c1, c2 = theta[p], theta[p + 1]

    today = datetime.date.today()
    last = today + datetime.timedelta(days=DAYS_AHEAD - 1)
    cur = max(r["season"] for r in rows)
    known = {lg: sorted(st.season_teams.get(lg, [])) for lg in LEAGUES}
    fixtures, unmatched, fx_dates = load_fixtures(today, last, known)
    # a game whose result is already in the ratings can't be estimated fairly any more
    done = {(r["date"], r["home"], r["away"]) for r in rows if r["date"] >= today}
    fixtures = [fx for fx in fixtures if (fx["date"], fx["home"], fx["away"]) not in done]
    market = load_market(today, last, known)
    managers = load_managers(known, today)
    absences, abs_note = load_absences(known)
    lu_hist, lu_conf = load_lineups(known, today)
    ga = fpl_ga_share(known)
    res, xg_slope, xg_sd = xg_residuals(samples, cur)
    outcomes = {}
    for r in rows:
        if r["season"] > cur - WOWY_SEASONS:
            d = r["date"].isoformat()
            hr = "W" if r["hg"] > r["ag"] else "D" if r["hg"] == r["ag"] else "L"
            outcomes[(d, r["home"])] = hr
            outcomes[(d, r["away"])] = {"W": "L", "D": "D", "L": "W"}[hr]
    wowy = wowy_table(lu_hist, res, xg_slope, xg_sd, cur, outcomes)
    team_dates = defaultdict(list)
    for r in rows:
        if r["season"] == cur and r["date"] < today:
            team_dates[r["home"]].append(r["date"].isoformat())
            team_dates[r["away"]].append(r["date"].isoformat())
    log(f"   with/without check: {sum(1 for v in wowy.values() for e in v.values() if e['say'])} players with enough games to count so far")
    record = live_record([r for r in rows if not r.get("filled")])     # scored only on full results
    sc = {k_: v["used"] for k_, v in record["scales"].items()} or {"lineup": 1.0, "news": 1.0, "manager": 1.0}
    log(f"   live record: {record['n']} saved estimates scored so far; adjustment sizes used: {sc}")
    journal = []

    # league tables for display
    tables = {}
    for lg in LEAGUES:
        order = sorted(known[lg], key=lambda t: (-st.table[t]["pts"], -st.table[t]["gd"], -st.table[t]["gf"]))
        tables[lg] = {t: i + 1 for i, t in enumerate(order)}

    matches = []
    for fx in fixtures:
        lg, h, a = fx["lg"], fx["home"], fx["away"]
        day = fx["date"]
        f, info = features_on(st, lg, h, a, day, fx_dates)
        # adjustments that history cannot test, in rating points
        mh, mh_txt = manager_adjust(h, managers, st, today)
        ma, ma_txt = manager_adjust(a, managers, st, today)
        # a confirmed line-up (with enough history to judge it) replaces the injury-news guess
        lineup, team_abs = {}, {}
        for t_ in (h, a):
            conf = lu_conf.get((t_, day.isoformat()))
            lu = lineup_adjust(t_, conf, lu_hist, ga, wowy, team_dates) if conf else None
            lineup[t_] = lu
            team_abs[t_] = lu["items"] if lu and lu["n_hist"] >= 3 else absences.get(t_, [])
            if lu and lu["n_hist"] >= 3 and abs(lu.get("net", 0) - sum(x["points"] for x in lu["items"])) >= 0.05:
                team_abs[t_] = lu["items"] + [{"player": "Smaller changes", "pos": "", "type": "several players",
                                               "points": round(lu["net"] - sum(x["points"] for x in lu["items"]), 1),
                                               "share": None, "basis": "starts", "why": "the rest of the line-up changes added together"}]
        ab_h = sum(x["points"] for x in team_abs[h])
        ab_a = sum(x["points"] for x in team_abs[a])
        ab_h, ab_a = max(ab_h, -80), max(ab_a, -80)
        kind_h = "lineup" if lineup[h] and lineup[h]["n_hist"] >= 3 else "news"
        kind_a = "lineup" if lineup[a] and lineup[a]["n_hist"] >= 3 else "news"
        # sizes learned from the live record (1.0 until there is enough evidence)
        extra = {"manager": sc["manager"] * (mh - ma) / 100.0,
                 "absences": (sc[kind_h] * ab_h - sc[kind_a] * ab_a) / 100.0}
        contrib = {n: beta[n] * f[n] for n in names}
        contrib["manager"] = beta["elo"] * extra["manager"]
        contrib["absences"] = beta["elo"] * extra["absences"]
        eta = sum(contrib.values())
        pm = probs(eta, c1, c2)
        # What our model said before the line-ups: the same, but using injury news for both teams.
        pm_pre = None
        if kind_h == "lineup" or kind_a == "lineup":
            news = {t_: max(sum(x["points"] for x in absences.get(t_, [])), -80) for t_ in (h, a)}
            eta_pre = eta - contrib["absences"] + beta["elo"] * sc["news"] * (news[h] - news[a]) / 100.0
            pm_pre = probs(eta_pre, c1, c2)
        mk = market.get((lg, h, a))
        pk, margin = market_ad(mk["avg"]) if mk else (None, None)
        pb = blend(pm, pk, wm, wk) if pk else pm
        # each component's effect on the home-win chance: model with vs without it
        parts = []
        labels = dict(FEATURES)
        labels["manager"] = "Manager change (not back-tested; small fixed size)"
        labels["absences"] = ("Confirmed line-ups: missing regulars and returns (not back-tested)"
                              if (lineup[h] or lineup[a]) else "Injuries / suspensions / returns (not back-tested)")
        for n in names + ["manager", "absences"]:
            without = probs(eta - contrib[n], c1, c2)
            parts.append({"key": n, "label": labels[n], "rating_pts": round(contrib[n] / beta["elo"] * 100, 1),
                          "home_pct": round((pm[2] - without[2]) * 100, 1),
                          "away_pct": round((pm[0] - without[0]) * 100, 1)})
        flip = lambda v: [v[2], v[1], v[0]] if v else None   # back to [home, draw, away]
        journal.append({"lg": lg, "date": day.isoformat(), "ko": fx["ko"], "home": h, "away": a,
                        "odds": [mk["avg"][0], mk["avg"][1], mk["avg"][2]] if mk else None,
                        "n_books": mk.get("n_books") if mk else None,
                        "market": pk, "model": pm, "final": pb, "wm": wm,
                        "eta_base": eta - contrib["manager"] - contrib["absences"], "c1": c1, "c2": c2,
                        "per_pt": beta["elo"] / 100.0, "mh": mh, "ma": ma, "ab_h": ab_h, "ab_a": ab_a,
                        "kind_h": kind_h, "kind_a": kind_a,
                        "parts": {n: round(contrib[n] / beta["elo"] * 100, 1) for n in contrib},
                        "missing_h": [[x["player"], x["type"], x["points"]] for x in team_abs[h]],
                        "missing_a": [[x["player"], x["type"], x["points"]] for x in team_abs[a]]})
        matches.append({
            "lg": lg, "league": LEAGUE_NAMES[lg], "date": day.isoformat(), "ko": fx["ko"], "ko_utc": fx["ko_utc"], "home": h, "away": a, "venue": fx["venue"],
            "pos_h": tables[lg].get(h), "pos_a": tables[lg].get(a),
            "played_h": st.table[h]["p"], "played_a": st.table[a]["p"],
            "pts_h": st.table[h]["pts"], "pts_a": st.table[a]["pts"],
            "odds": mk, "market": flip(pk), "margin": round(margin, 4) if margin is not None else None,
            "model": flip(pm), "final": flip(pb), "model_pre": flip(pm_pre),
            "parts": parts, "info": info, "raw": {k: round(v, 3) for k, v in f.items()},
            "manager_h": mh_txt, "manager_a": ma_txt,
            "absent_h": team_abs[h], "absent_a": team_abs[a],
            "lineup_h": lineup[h], "lineup_a": lineup[a],
            "lineup_hist_h": len(lu_hist.get(h, [])), "lineup_hist_a": len(lu_hist.get(a, [])),
            "xg_source": "real expected goals" if cur >= 2026 else "shot-based estimate",
        })
    matches.sort(key=lambda m: (m["date"], LEAGUES.index(m["lg"]), m["ko"], m["home"]))
    n_saved = journal_save(journal)

    data = {
        "generated": datetime.datetime.now().strftime("%A %d %B %Y, %H:%M"),
        "from": today.isoformat(), "to": last.isoformat(),
        "days": [{"iso": d, "label": f"{datetime.date.fromisoformat(d):%A} {int(d[8:])} {datetime.date.fromisoformat(d):%B}"}
                 for d in sorted({m["date"] for m in matches})],
        "matches": matches, "unmatched": unmatched,
        "odds_count": sum(1 for m in matches if m["odds"]),
        "odds_live": sum(1 for m in matches if m["odds"] and m["odds"].get("n_books")),
        "odds_latest": max([m["odds"]["asof"] for m in matches if m["odds"] and m["odds"].get("asof")] or [""]),
        "odds_api_left": (json.load(open(os.path.join(RAW, "odds_api_meta.json"))).get("remaining")
                          if os.path.exists(os.path.join(RAW, "odds_api_meta.json")) else None),
        "absence_sources": abs_note,
        "lineups_confirmed": sum(1 for m in matches if m["lineup_h"] and m["lineup_a"]),
        "lineup_history_matches": len(glob.glob(os.path.join(RAW, "lineups", "lineup_*.json"))),
        "lineups_enabled": os.path.exists(os.path.join(HERE, "highlightly_key.txt")),
        "manual_absences_rows": sum(len(v) for v in absences.values()) if os.path.exists(os.path.join(HERE, "manual_absences.csv")) else 0,
        "backtest": {k: params[k] for k in ("coefs", "cuts", "wm", "wk", "train_seasons", "test_from", "n_train",
                                            "results", "by_season", "flag_check", "calibration", "fitted")},
        "xg_proxy": [round(proxy[0], 3), round(proxy[1], 3)],
        "filled_results": len(filled),
        "last_result": max(r["date"] for r in rows).strftime("%d %B %Y"),
        "live_record": record, "journal_saved_this_week": n_saved,
        "seasons": {"prod": params.get("prod_seasons"), "n_prod": params.get("n_prod")},
    }
    with open(os.path.join(OUT, "football.js"), "w", encoding="utf-8") as fh:
        fh.write("window.FOOTBALL = ")
        json.dump(data, fh, ensure_ascii=False)
        fh.write(";\n")
    log(f"   {len(matches)} matches from {today} to {last}, bookmaker odds for {data['odds_count']}.")
    if unmatched:
        log("   could not match team names for:", unmatched)
    log("Done. Open football.html")


if __name__ == "__main__":
    main()
