"""Records downloads and endorsements of all my Nexus mods and writes tracker.html.

Run every 5 minutes on the PC by the Windows task "Nexus Mod Tracker", and with --web by GitHub
for https://sarojratul.github.io/nexus-tracker (public repo sarojratul/nexus-tracker, same files).
Self-check: python tracker.py --test
"""
import json
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
UPLOADER = 202154717  # dCharisma1
METRICS = ("total", "unique", "endorsements")
DAYS = 8  # history sent to the page; the database keeps everything
API = "https://api.nexusmods.com/v2/graphql"
# The file behind "Unique DLs" and "Total DLs" on the mod pages. The only source of the unique
# count, but its download columns can stand still for hours while the API's total is live.
CSV = "https://staticstats.nexusmods.com/live_download_counts/mods/%d.csv"
DAILY = "https://staticstats.nexusmods.com/mod_monthly_stats/%d/%d.json"  # downloads per day, made once a day
# shortcut: one page of 50 mods, add paging when there are more than 50
QUERY = """{ mods(count:50, filter:{uploaderId:[{value:"%d",op:EQUALS}]}) {
  totalCount nodes { modId name pictureUrl downloads endorsements createdAt game { id name domainName } } } }""" % UPLOADER

SCHEMA = """
CREATE TABLE IF NOT EXISTS mods(game INT, id INT, name TEXT, game_name TEXT, url TEXT, created INT, PRIMARY KEY(game, id));
CREATE TABLE IF NOT EXISTS pictures(game INT, id INT, url TEXT, PRIMARY KEY(game, id));
CREATE TABLE IF NOT EXISTS counts(game INT, id INT, metric TEXT, t INT, value INT, PRIMARY KEY(game, id, metric, t));
CREATE TABLE IF NOT EXISTS readings(metric TEXT, t INT, PRIMARY KEY(metric, t));
CREATE TABLE IF NOT EXISTS daily(game INT, id INT, day TEXT, value INT, PRIMARY KEY(game, id, day));
CREATE TABLE IF NOT EXISTS daily_total(game INT, id INT, day TEXT, total INT, PRIMARY KEY(game, id));
"""


def fetch(url, body=None):
    headers = {"User-Agent": "mod-stats-tracker/1.0", "Content-Type": "application/json"}
    with urlopen(Request(url, body, headers), timeout=30) as r:
        return r.headers, r.read().decode("utf-8")


def record(db, game, mod, metric, t, value):
    """Store a count only when it changed. A mod uploaded after tracking began starts from 0."""
    old = db.execute("SELECT t, value FROM counts WHERE game=? AND id=? AND metric=? ORDER BY t DESC LIMIT 1",
                     (game, mod, metric)).fetchone()
    if old is None:
        started = db.execute("SELECT MIN(t) FROM readings").fetchone()[0]
        created = db.execute("SELECT created FROM mods WHERE game=? AND id=?", (game, mod)).fetchone()[0]
        if started is not None and started < created < t:
            db.execute("INSERT INTO counts VALUES(?,?,?,?,0)", (game, mod, metric, created))
    elif t <= old[0] or value == old[1]:  # an older cached copy, or no change
        return
    elif value < old[1] and metric != "endorsements":  # downloads never go down: a source that lags
        return
    db.execute("INSERT INTO counts VALUES(?,?,?,?,?)", (game, mod, metric, t, value))


def poll(db):
    """Read Nexus once. Returns the errors; one failed source does not stop the others."""
    now = int(time.time())
    reply = json.loads(fetch(API, json.dumps({"query": QUERY}).encode())[1])
    if reply.get("errors") or not reply["data"]["mods"]["nodes"]:
        raise RuntimeError("Nexus API: %s" % (reply.get("errors") or "no mods returned"))
    mods = reply["data"]["mods"]["nodes"]
    for m in mods:
        g = m["game"]
        db.execute("INSERT OR REPLACE INTO mods VALUES(?,?,?,?,?,?)", (
            int(g["id"]), m["modId"], m["name"], g["name"],
            "https://www.nexusmods.com/%s/mods/%d" % (g["domainName"], m["modId"]),
            int(datetime.fromisoformat(m["createdAt"].replace("Z", "+00:00")).timestamp())))
        if (m["pictureUrl"] or "").startswith("https://"):
            db.execute("INSERT OR REPLACE INTO pictures VALUES(?,?,?)", (int(g["id"]), m["modId"], m["pictureUrl"]))
        record(db, int(g["id"]), m["modId"], "endorsements", now, m["endorsements"])

    errors = []
    readings = {("endorsements", now), ("total", now)}
    page_total = {}
    for game in sorted({int(m["game"]["id"]) for m in mods}):
        try:
            headers, text = fetch(CSV % game)
            # Nexus caches this file, so a count belongs to the time the file was made.
            t = int(parsedate_to_datetime(headers["Last-Modified"]).timestamp())
            rows = {int(r[0]): r for r in (line.split(",") for line in text.split())}
            for m in mods:
                if int(m["game"]["id"]) == game and m["modId"] in rows:
                    page_total[game, m["modId"]] = int(rows[m["modId"]][1])
                    record(db, game, m["modId"], "unique", t, int(rows[m["modId"]][2]))
            readings.add(("unique", t))
        except Exception as e:
            errors.append("unique downloads for game %d: %s" % (game, e))
    for m in mods:
        key = int(m["game"]["id"]), m["modId"]
        record(db, *key, "total", now, max(m["downloads"], page_total.get(key, 0)))

    last_daily = db.execute("SELECT MAX(t) FROM readings WHERE metric='daily'").fetchone()[0] or 0
    if now - last_daily > 6 * 3600:
        for m in mods:
            key = int(m["game"]["id"]), m["modId"]
            try:
                stats = json.loads(fetch(DAILY % key)[1])
                db.executemany("INSERT OR REPLACE INTO daily VALUES(?,?,?,?)",
                               [(*key, day, n) for day, n in stats["mod_daily_counts"].items()])
                db.execute("INSERT OR REPLACE INTO daily_total VALUES(?,?,?,?)",
                           (*key, stats["last_updated"][:10], stats["total_downloads"]))
            except Exception as e:
                if getattr(e, "code", None) != 404:  # a new mod has no file on its first day
                    errors.append("daily downloads of %s: %s" % (m["name"], e))
        readings.add(("daily", now))
    db.executemany("INSERT OR IGNORE INTO readings VALUES(?,?)", readings)
    return errors


def local_day(t):
    return datetime.fromtimestamp(t).date().isoformat()


def per_day(db, game, mod, metric, events, now_value):
    """Gain per local day. For total downloads Nexus's own daily numbers fill in the time before tracking."""
    days = {}
    for t, gain in events:
        days[local_day(t)] = days.get(local_day(t), 0) + gain
    made = db.execute("SELECT day, total FROM daily_total WHERE game=? AND id=?", (game, mod)).fetchone()
    if metric == "total" and made:
        last, total = made
        later = {d: n for d, n in days.items() if d > last}
        days = dict(db.execute("SELECT day, value FROM daily WHERE game=? AND id=? AND day<=?", (game, mod, last)))
        # What came after Nexus made its daily file still belongs to that file's last, unfinished day.
        days[last] = days.get(last, 0) + max(0, now_value - total - sum(later.values()))
        days.update(later)
    return days


def week_trend(days, since, today):
    """[last 7 full days, the 7 before], or None while there are not 14 full days of data."""
    if since > (today - timedelta(14)).isoformat():
        return None
    total = lambda a, b: sum(days.get((today - timedelta(n)).isoformat(), 0) for n in range(a, b))
    return [total(1, 8), total(8, 15)]


def summary(db, now):
    """Everything the page shows. Events are [time, gain]."""
    since = now - DAYS * 86400
    today = date.fromisoformat(local_day(now))
    started = {m: db.execute("SELECT MIN(t) FROM readings WHERE metric=?", (m,)).fetchone()[0] for m in METRICS}
    pictures = {(game, mod): url for game, mod, url in db.execute("SELECT * FROM pictures")}
    mods = []
    for game, mod, name, game_name, url, created in db.execute("SELECT * FROM mods").fetchall():
        out = {"id": "%d-%d" % (game, mod), "name": name, "game": game_name, "url": url, "created": local_day(created),
               "picture": pictures.get((game, mod))}
        for metric in METRICS:
            rows = db.execute("SELECT t, value FROM counts WHERE game=? AND id=? AND metric=? ORDER BY t",
                              (game, mod, metric)).fetchall()
            events = [[t, value - before] for (_, before), (t, value) in zip(rows, rows[1:])]
            count = rows[-1][1] if rows else None
            days = per_day(db, game, mod, metric, events, count or 0)
            first = created if metric == "total" else max(created, started[metric] or now)
            out[metric] = {
                "now": count, "last": max((t for t, gain in events if gain > 0), default=None),
                "events": [e for e in events if e[0] > since],
                "days": {d: n for d, n in sorted(days.items()) if n},
                "trend": week_trend(days, local_day(first), today)}
        mods.append(out)
    mods.sort(key=lambda m: -(m["total"]["now"] or 0))
    read = {m: [t for (t,) in db.execute("SELECT t FROM readings WHERE metric=? AND t>? ORDER BY t", (m, since))]
            for m in METRICS}
    return {"now": now, "today": today.isoformat(), "started": started, "read": read, "mods": mods}


def write_page(data):
    page = (HERE / "template.html").read_text("utf-8")
    page = page.replace("/*DATA*/null", json.dumps(data).replace("<", "\\u003c"))
    tmp = HERE / "data" / "tracker.tmp"
    tmp.write_text(page, "utf-8")
    os.replace(tmp, HERE / "tracker.html")


def main():
    (HERE / "data").mkdir(exist_ok=True)
    db = sqlite3.connect(HERE / "data" / "history.sqlite", timeout=60)
    db.executescript(SCHEMA)
    try:
        with db:
            errors = poll(db)
    except Exception as e:
        errors = [str(e)]
    data = summary(db, int(time.time()))
    data["errors"] = errors
    data["web"] = "--web" in sys.argv  # run by GitHub for the webpage, not by this PC
    data["checked"] = db.execute("SELECT MAX(t) FROM readings WHERE metric='endorsements'").fetchone()[0]
    write_page(data)
    if errors and sys.stderr:  # pythonw has no console
        print("\n".join(errors), file=sys.stderr)
    return 1 if errors else 0


def test():
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    h = 3600
    base = int(datetime(2026, 3, 20, 8).timestamp())
    db.execute("INSERT INTO mods VALUES(1, 1, 'old', 'G', '', ?)", (base - 40 * 24 * h,))
    db.execute("INSERT INTO mods VALUES(1, 2, 'new', 'G', '', ?)", (base + h,))
    db.executemany("INSERT INTO readings VALUES(?, ?)", [("total", base), ("endorsements", base)])
    record(db, 1, 1, "total", base, 100)
    record(db, 1, 1, "total", base + 10, 100)         # no change
    record(db, 1, 1, "total", base + h, 103)          # +3
    record(db, 1, 1, "total", base + h - 5, 104)      # stale cached copy, ignored
    record(db, 1, 1, "total", base + h + 60, 105)     # +2
    record(db, 1, 1, "total", base + 2 * h, 104)      # downloads never go down
    record(db, 1, 2, "total", base + 2 * h, 7)        # uploaded after the start: all 7 count
    for t, n in ((0, 5), (h, 6), (2 * h, 5)):         # endorsed, then taken back
        record(db, 1, 1, "endorsements", base + t, n)
    # Nexus: 10 a day on March 6 to 12, 5 a day on 13 to 19, 2 so far on the 20th, 98 in all by then.
    db.executemany("INSERT INTO daily VALUES(1, 1, ?, ?)",
                   [("2026-03-%02d" % d, 10 if d < 13 else 5 if d < 20 else 2) for d in range(6, 21)])
    db.execute("INSERT INTO daily_total VALUES(1, 1, '2026-03-20', 98)")
    old, new = summary(db, base + 3 * h)["mods"]
    assert old["total"]["events"] == [[base + h, 3], [base + h + 60, 2]], old["total"]
    assert (old["total"]["now"], old["total"]["last"]) == (105, base + h + 60)
    assert old["total"]["days"]["2026-03-20"] == 2 + 105 - 98
    assert old["total"]["trend"] == [35, 70]
    assert old["endorsements"]["last"] == base + h and old["endorsements"]["events"][1] == [base + 2 * h, -1]
    assert old["endorsements"]["trend"] is None and new["total"]["trend"] is None
    assert new["total"]["events"] == [[base + 2 * h, 7]] and new["unique"]["now"] is None
    print("ok")


if __name__ == "__main__":
    sys.exit(test() if "--test" in sys.argv else main())
