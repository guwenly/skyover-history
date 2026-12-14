"""Create small anonymous daily estimates from public adsb.lol archives on a hosted runner."""
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
import urllib.error
from collections import Counter

from download import ROOT, fetch
from prepare import prepare, AIRPORTS


def compact(value):
    return json.dumps(value, separators=(",", ":"))


def shard(cs):
    h = 2166136261
    for char in cs:
        h = ((h ^ ord(char)) * 16777619) & 127
    return h


def pack(day, source, rows):
    start = int(dt.datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
    catalog = {a[0] for group in AIRPORTS.values() for a in group}
    parts = [{} for _ in range(128)]
    counts = Counter()
    airports = set()
    occurrences = Counter(tuple(r[:3]) for r in rows)
    for cs, kind, icao, ts, gap, _, *flags in rows:
        if not (re.fullmatch("[A-Z]{3}[0-9][A-Z0-9]{0,4}", cs) and icao in catalog
                and kind in ("arrival", "departure") and 0 <= ts-start < 86400 and 1 <= gap <= 120):
            raise ValueError("Invalid movement")
        if occurrences[cs, kind, icao] != 1:
            counts["skipped"] += 1
            continue
        event = [icao, ts-start, gap if kind == "arrival" else -gap]
        if flags and flags[0]:
            event.append(1)
            counts["airborne"] += 1
        parts[shard(cs)].setdefault(cs, []).append(event)
        airports.add(icao)
        counts[kind] += 1
    payloads = list(map(compact, parts))
    body = "\n".join(payloads)
    if max(map(len, payloads)) > 94000 or len(body) > 6900000:
        raise ValueError("Size limit")
    manifest = dict(day=day, tag=source["tag"], sha256=[a["digest"] for a in source["assets"]],
                    batch=hashlib.sha256((day+compact(payloads)).encode()).hexdigest(),
                    checksum=hashlib.sha256((day+"\n"+body).encode()).hexdigest(),
                    version=2, airborne=counts["airborne"], source="adsb.lol", license="ODbL-1.0", airports=len(airports),
                    callsigns=sum(map(len, parts)), arrival=counts["arrival"],
                    departure=counts["departure"], skipped=counts["skipped"])
    return manifest, body


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, timeout=120)


def build(day, backfill=False):
    tag = "v"+day.replace("-", ".")+"-planes-readsb-prod-0"
    repo = "adsblol/globe_history_"+day[:4]
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
                                    headers={"Authorization": "Bearer "+os.environ["GH_TOKEN"]})
        with urllib.request.urlopen(req, timeout=30) as response:
            release = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            if backfill:
                raise
            print(day, "pending")
            return
        raise
    folder = ROOT / day
    try:
        fetch(day, release)
        prepare(day)
        source = json.loads((folder/"verified.json").read_text())
        manifest, body = pack(day, source, json.loads((folder/"candidates.json").read_text()))
        if min(manifest["arrival"], manifest["departure"]) < 500 or manifest["airports"] < 50:
            raise ValueError("Insufficient coverage")
        summary = folder/"summary.ndjson"
        summary.write_text(compact(manifest)+"\n"+body+"\n")
        if not 1 <= (dt.datetime.now(dt.UTC).date()-dt.date.fromisoformat(day)).days <= (35 if backfill else 5):
            return
        notes = (f"Estimates from [adsb.lol contributors](https://github.com/{repo}/releases/tag/{tag}) "
                 "under [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/). "
                 "Airport coordinates from OurAirports. Coverage varies.")
        print(gh("release", "create", "day-"+day, str(summary), "--target", os.environ["GITHUB_SHA"],
                 "--title", "Movement estimates "+day, "--notes", notes))
        print(compact(manifest))
    finally:
        if folder.exists():
            shutil.rmtree(folder)


def main():
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("This job requires a GitHub-hosted runner")
    today = dt.datetime.now(dt.UTC).date()
    if os.getenv("BACKFILL_DAY"):
        day = dt.date.fromisoformat(os.environ["BACKFILL_DAY"])
        if not 1 <= (today-day).days <= 35:
            raise ValueError("Backfill date outside retention")
        tag = "day-"+day.isoformat()
        releases = json.loads(gh("release", "list", "--limit", "100", "--json", "tagName,isDraft"))
        if not any(r["tagName"]==tag and not r["isDraft"] for r in releases):
            build(day.isoformat(), backfill=True)
        return
    days = [(today-dt.timedelta(days=i)).isoformat() for i in range(1, 6)]
    releases = json.loads(gh("release", "list", "--limit", "100", "--json", "tagName,isDraft,name"))
    published = set()
    for r in releases:
        tag = r["tagName"]
        if not re.fullmatch("day-[0-9]{4}-[0-9]{2}-[0-9]{2}", tag) or r["name"] != "Movement estimates "+tag[4:]:
            continue
        if tag[4:] < days[-1] or r["isDraft"]:
            gh("release", "delete", tag, "--cleanup-tag", "--yes")
        else:
            published.add(tag[4:])
    failed = []
    for day in days:
        if day in published:
            continue
        try:
            build(day)
        except Exception as error:
            print(day, type(error).__name__, str(error)[:180])
            failed.append(day)
    if failed:
        raise RuntimeError("Check failed days: "+", ".join(failed))


if __name__ == "__main__":
    main()
