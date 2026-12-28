"""cloud_refresh.py - the refresh that runs on GitHub's computers (see .github/workflows/refresh.yml),
so the page stays up to date while the PC is off.  Not used on the PC.

GitHub starts it every 15 minutes during the day.  Most of the time it decides there is nothing to
do and stops within seconds.  It does a full refresh when:
  - a game kicks off within the next 85 minutes, or kicked off in the last 10  (line-ups, odds), or
  - the last full refresh was about 3 hours ago or more, or
  - it was started by hand, or the program files were changed.

Everything the app remembers between runs (downloads, line-up history, saved estimates) is kept as one
encrypted file attached to the repository's "state" release.  Usage:
    cloud_refresh.py restore | refresh | save
"""
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
STATE = ["data_raw", "data/history", "data/model_params.json", "data/football.js", "data/cloud_last.json"]
SITE = ["football.html", "football_icon.png", "football.ico", "icon-192.png", "icon-512.png",
        "app.webmanifest", "sw.js", "data/football.js", "data/status.js"]
TAG = "state"
CIPHER = ["-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:STATE_PASSWORD"]


def now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def run(*cmd, **k):
    return subprocess.run(cmd, check=True, text=True, **k)


# ---------------------------------------------------------------- remembered data
def assets():
    r = subprocess.run(["gh", "release", "view", TAG, "--json", "assets"], text=True, capture_output=True)
    if r.returncode:
        if "not found" in r.stderr.lower():
            return None
        sys.exit("Could not look up the saved data: " + r.stderr)
    return sorted(a["name"] for a in json.loads(r.stdout)["assets"] if a["name"].startswith("state-"))


def pack(out):
    with tarfile.open("state.tgz", "w:gz") as t:
        for p in STATE:
            if os.path.exists(p):
                t.add(p)
    try:
        run("openssl", "enc", "-e", "-salt", *CIPHER, "-in", "state.tgz", "-out", out)
    finally:
        os.remove("state.tgz")


def unpack(path):
    try:
        run("openssl", "enc", "-d", *CIPHER, "-in", path, "-out", "state.tgz")
        with tarfile.open("state.tgz") as t:
            t.extractall(".", filter="data")
    finally:
        if os.path.exists("state.tgz"):
            os.remove("state.tgz")


def restore():
    names = assets()
    if not names:
        print("No saved data yet: starting from scratch.")
        return
    for name in reversed(names):              # newest first; fall back to an older copy if damaged
        try:
            run("gh", "release", "download", TAG, "--pattern", name, "--clobber")
            unpack(name)
            print("Restored", name)
            return
        except (subprocess.CalledProcessError, tarfile.TarError, EOFError, OSError) as e:
            print("Could not use", name, "-", type(e).__name__)
        finally:
            if os.path.exists(name):
                os.remove(name)
    # never carry on with nothing: that would lose the history
    sys.exit("None of the saved copies could be opened. Is the STATE_PASSWORD secret right?")


def save():
    if assets() is None:
        run("gh", "release", "create", TAG, "--prerelease", "--title", "Saved data (encrypted)",
            "--notes", "The app's own memory between refreshes. Please don't delete.")
    name = f"state-{now():%Y%m%d-%H%M%S}.enc"
    pack(name)
    run("gh", "release", "upload", TAG, name)
    # keep the 3 newest copies, plus the last one of each of the past 7 days
    names = assets()
    last_of_day = {n[6:14]: n for n in names}
    keep = set(names[-3:]) | {last_of_day[d] for d in sorted(last_of_day)[-7:]}
    for n in names:
        if n not in keep:
            subprocess.run(["gh", "release", "delete-asset", TAG, n, "--yes"])
    print("Saved", name)


# ---------------------------------------------------------------- refresh
def due():
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        return "started by hand, or the program changed"
    try:
        last = datetime.datetime.fromisoformat(json.load(open("data/cloud_last.json"))["time"])
    except (OSError, ValueError, KeyError):
        return "first run"
    t = now()
    if (t - last).total_seconds() > 2.8 * 3600:
        return "3 hours since the last refresh"
    for f in glob.glob("data_raw/fixtures_E?.json"):
        for m in json.load(open(f, encoding="utf-8")):
            try:
                ko = datetime.datetime.strptime(m["DateUtc"][:16], "%Y-%m-%d %H:%M")
            except (KeyError, TypeError, ValueError):
                continue
            if -10 <= (ko - t).total_seconds() / 60 <= 85:
                return "a kick-off is close"
    return None


def refresh():
    why = due()
    ran = bool(why)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"ran={'true' if ran else 'false'}\n")
    if not ran:
        print("Nothing due yet.")
        return
    print("Refreshing:", why)
    for var, name in (("ODDS_API_KEY", "odds_api_key.txt"), ("HIGHLIGHTLY_KEY", "highlightly_key.txt")):
        if os.environ.get(var):
            with open(name, "w") as f:
                f.write(os.environ[var].strip())
    os.makedirs("data", exist_ok=True)
    with open("data/cloud_last.json", "w") as f:
        json.dump({"time": now().isoformat(timespec="seconds")}, f)
    r = subprocess.run([sys.executable, "fetch_data.py"], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(r.stdout, flush=True)
    problem = r.returncode or "FAILED" in r.stdout or "GAVE UP" in r.stdout
    run(sys.executable, "model.py")           # if this fails the page simply stays as it was
    status = {"cloud": True, "state": "partial" if problem else "done", "time": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
              "message": "Some sources could not be reached, so part of the data may be older." if problem else ""}
    with open("data/status.js", "w", encoding="utf-8") as f:
        f.write("window.REFRESH_STATUS = " + json.dumps(status) + ";\n")
    # only these files are ever published: never the keys or the downloaded data
    shutil.rmtree("_site", ignore_errors=True)
    for p in SITE:
        os.makedirs(os.path.join("_site", os.path.dirname(p)), exist_ok=True)
        shutil.copy(p, os.path.join("_site", p))
    with open("_site/index.html", "w", encoding="utf-8") as f:
        f.write('<!DOCTYPE html><meta charset="utf-8"><meta name="robots" content="noindex"><title>Football Estimates</title>'
                '<meta http-equiv="refresh" content="0; url=football.html"><a href="football.html">Football Estimates</a>\n')
    with open("_site/robots.txt", "w") as f:
        f.write("User-agent: *\nDisallow: /\n")


if __name__ == "__main__":
    {"restore": restore, "refresh": refresh, "save": save}[sys.argv[1]]()
