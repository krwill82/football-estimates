"""Team names and rough ground locations.

football-data.co.uk names are the 'official' names inside this program.  Other
sources (fixture list, Wikipedia, Fantasy Premier League) spell clubs differently,
so ALIASES maps their spellings across.  COORDS are approximate ground locations
(latitude, longitude), only used to estimate how far the away side travels.
"""
import math

ALIASES = {
    "man utd": "Man United", "manchester united": "Man United", "manchester city": "Man City",
    "spurs": "Tottenham", "tottenham hotspur": "Tottenham", "nottingham forest": "Nott'm Forest",
    "mk dons": "Milton Keynes Dons", "peterborough united": "Peterboro", "peterborough": "Peterboro",
    "sheffield wednesday": "Sheffield Weds", "bristol rovers": "Bristol Rvs",
    "queens park rangers": "QPR", "west bromwich albion": "West Brom", "west bromwich": "West Brom",
    "wolverhampton wanderers": "Wolves", "wolverhampton": "Wolves",
    "brighton & hove albion": "Brighton", "brighton and hove albion": "Brighton",
    "newcastle united": "Newcastle", "leeds united": "Leeds", "west ham united": "West Ham",
    "afc bournemouth": "Bournemouth", "wimbledon": "AFC Wimbledon", "dagenham & redbridge": "Dag and Red",
    "forest green rovers": "Forest Green", "harrogate town": "Harrogate", "sutton united": "Sutton",
    "crawley town": "Crawley Town", "fleetwood town": "Fleetwood Town", "newport county": "Newport County",
    "hull city": "Hull", "coventry city": "Coventry", "ipswich town": "Ipswich",
}

COORDS = {
    "AFC Wimbledon": (51.431, -0.191), "Accrington": (53.765, -2.371), "Arsenal": (51.555, -0.108),
    "Aston Villa": (52.509, -1.885), "Barnet": (51.603, -0.282), "Barnsley": (53.552, -1.468),
    "Barrow": (54.118, -3.226), "Birmingham": (52.476, -1.868), "Blackburn": (53.729, -2.489),
    "Blackpool": (53.805, -3.048), "Bolton": (53.581, -2.536), "Bournemouth": (50.735, -1.838),
    "Bradford": (53.804, -1.759), "Brentford": (51.491, -0.289), "Brighton": (50.862, -0.083),
    "Bristol City": (51.440, -2.620), "Bristol Rvs": (51.486, -2.583), "Bromley": (51.390, 0.022),
    "Burnley": (53.789, -2.230), "Burton": (52.822, -1.627), "Bury": (53.580, -2.296),
    "Cambridge": (52.212, 0.154), "Cardiff": (51.473, -3.203), "Carlisle": (54.896, -2.914),
    "Charlton": (51.486, 0.036), "Chelsea": (51.482, -0.191), "Cheltenham": (51.906, -2.060),
    "Chesterfield": (53.254, -1.426), "Colchester": (51.923, 0.898), "Coventry": (52.448, -1.496),
    "Crawley Town": (51.100, -0.195), "Crewe": (53.087, -2.436), "Crystal Palace": (51.398, -0.086),
    "Dag and Red": (51.548, 0.160), "Derby": (52.915, -1.447), "Doncaster": (53.510, -1.114),
    "Everton": (53.425, -3.004), "Exeter": (50.731, -3.521), "Fleetwood Town": (53.917, -3.025),
    "Forest Green": (51.700, -2.240), "Fulham": (51.475, -0.222), "Gillingham": (51.384, 0.561),
    "Grimsby": (53.570, -0.046), "Harrogate": (53.990, -1.538), "Hartlepool": (54.689, -1.212),
    "Huddersfield": (53.654, -1.768), "Hull": (53.746, -0.368), "Ipswich": (52.055, 1.145),
    "Leeds": (53.778, -1.572), "Leicester": (52.620, -1.142), "Leyton Orient": (51.560, -0.013),
    "Lincoln": (53.218, -0.541), "Liverpool": (53.431, -2.961), "Luton": (51.884, -0.432),
    "Macclesfield": (53.243, -2.127), "Man City": (53.483, -2.200), "Man United": (53.463, -2.291),
    "Mansfield": (53.138, -1.201), "Middlesbrough": (54.578, -1.217), "Millwall": (51.486, -0.051),
    "Milton Keynes Dons": (52.010, -0.733), "Morecambe": (54.062, -2.869), "Newcastle": (54.976, -1.622),
    "Newport County": (51.588, -2.988), "Northampton": (52.235, -0.934), "Norwich": (52.622, 1.309),
    "Nott'm Forest": (52.940, -1.133), "Notts County": (52.943, -1.137), "Oldham": (53.555, -2.129),
    "Oxford": (51.716, -1.208), "Peterboro": (52.565, -0.240), "Plymouth": (50.388, -4.151),
    "Port Vale": (53.050, -2.193), "Portsmouth": (50.796, -1.064), "Preston": (53.772, -2.688),
    "QPR": (51.509, -0.232), "Reading": (51.422, -0.983), "Rochdale": (53.621, -2.180),
    "Rotherham": (53.428, -1.362), "Salford": (53.514, -2.277), "Scunthorpe": (53.587, -0.695),
    "Sheffield United": (53.370, -1.471), "Sheffield Weds": (53.411, -1.501), "Shrewsbury": (52.689, -2.749),
    "Southampton": (50.906, -1.391), "Southend": (51.549, 0.702), "Stevenage": (51.890, -0.193),
    "Stockport": (53.400, -2.150), "Stoke": (52.988, -2.176), "Sunderland": (54.915, -1.388),
    "Sutton": (51.365, -0.192), "Swansea": (51.643, -3.935), "Swindon": (51.565, -1.771),
    "Tottenham": (51.604, -0.066), "Tranmere": (53.374, -3.032), "Walsall": (52.566, -1.991),
    "Watford": (51.650, -0.402), "West Brom": (52.509, -1.964), "West Ham": (51.539, -0.017),
    "Wigan": (53.548, -2.654), "Wolves": (52.590, -2.130), "Wrexham": (53.052, -3.004),
    "Wycombe": (51.631, -0.800), "Yeovil": (50.950, -2.675), "York": (53.984, -1.053),
}


def distance_km(a, b):
    if a not in COORDS or b not in COORDS:
        return None
    (la1, lo1), (la2, lo2) = COORDS[a], COORDS[b]
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def to_fd(name, known):
    """Map any spelling to a football-data name from the list `known`. None if unsure."""
    if not name:
        return None
    n = " ".join(name.replace(" FC", "").replace("F.C.", "").split()).strip()
    if n in known:
        return n
    low = n.lower()
    if low in ALIASES and ALIASES[low] in known:
        return ALIASES[low]
    for k in known:
        if k.lower() == low:
            return k
    # "Birmingham City" -> "Birmingham": the football-data name is the first word(s)
    hits = [k for k in known if low.startswith(k.lower() + " ")]
    if len(hits) == 1:
        return hits[0]
    return None
