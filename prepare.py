"""Stream verified readsb tar parts into compact, reviewable movement candidates.
Python 3.11+, optionally orjson. No network or database writes.
"""
import datetime as dt
import gzip
import hashlib
import json
import math
import io
import re
import subprocess
import sys
import tarfile
from concurrent.futures import ProcessPoolExecutor
from collections import defaultdict, deque
from pathlib import Path

from download import ROOT

try:
    from orjson import loads
except ImportError:
    from json import loads

AIRPORTS = defaultdict(list)
catalog = Path(__file__).with_name("airports.json")
if not catalog.exists():
    catalog = ROOT.parents[1] / "app/SkyOver/Resources/airports.json"
for airport in json.loads(catalog.read_text()):
    coord = airport["coordinate"]
    lat, lon = coord["lat"], coord["lon"]
    AIRPORTS[math.floor(lat), math.floor(lon)].append((airport["icao"], lat, lon))


def nearest(lat, lon):
    # Only unambiguous ground fixes close to a catalogued airport.
    if abs(lat) > 85 or abs(lon) > 180 or not math.isfinite(lat+lon):
        return None
    scale = math.cos(math.radians(lat))
    choices = []
    for y in range(math.floor(lat)-1, math.floor(lat)+2):
        for x in range(math.floor(lon)-1, math.floor(lon)+2):
            for code, y0, x0 in AIRPORTS.get((y, (x+180)%360-180), ()):
                km = 111.2 * math.hypot(y0-lat, ((x0-lon+180)%360-180)*scale)
                if km <= 6:
                    choices.append((km, code))
    choices.sort()
    if not choices or choices[0][0] > 4.5 or (len(choices)>1 and choices[1][0]-choices[0][0] < 1.5):
        return None
    return choices[0][1]


def transition(points, i, arrival):
    # Adjacent surface/air fixes bracket the event. Require a second surface
    # fix and a consistent altitude change on the airborne side.
    step = -1 if arrival else 1
    air_i, ground_i = (i-1, i) if arrival else (i, i-1)
    ground, air = points[ground_i], points[air_i]
    gap = abs(ground[0] - air[0])
    if not 0 < gap <= 120 or not isinstance(air[3], (float, int)) or not 65 <= (air[4] or 0) <= 240:
        return None
    if (ground[4] or 0) > 180 or not 0 <= ground_i-step < len(points):
        return None
    other = points[ground_i-step]
    if other[3] != "ground" or abs(other[0]-ground[0]) > 180:
        return None
    if not all(isinstance(v, (int, float)) for v in (air[1], air[2], ground[1], ground[2])):
        return None
    dist = 111.2 * math.hypot(air[1]-ground[1], ((air[2]-ground[2]+180)%360-180)*math.cos(math.radians(ground[1])))
    if dist > min(10, gap * .14 + .4):
        return None
    calls = set()
    climb = 0
    last = air[0]
    for j in range(air_i, -1 if arrival else len(points), step):
        row = points[j]
        if abs(row[0]-air[0]) > 150 or abs(row[0]-last) > 60 or row[3] == "ground":
            break
        if j != air_i and points[max(j,j-step)][6] & 2:
            break
        last = row[0]
        if isinstance(row[3], (int,float)):
            climb = max(climb, row[3]-air[3])
        name = (row[8] or {}).get("flight")
        if name and name.strip():
            calls.add(name.strip().upper())
    if climb < 500 or len(calls) != 1:
        return None
    cs = calls.pop()
    if not re.fullmatch(r"[A-Z]{3}[0-9][A-Z0-9]{0,4}", cs):
        return None
    code = nearest(ground[1], ground[2])
    if not code:
        return None
    return cs, code, "arrival" if arrival else "departure", int((ground[0]+air[0])/2), math.ceil(gap)


def process(item):
    epoch, batch = item
    results = []
    for hx, data in batch:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            raw = gz.read(24_000_001)
        if len(raw) > 24_000_000:
            raise ValueError("Abnormal trace size")
        if b'"ground"' not in raw or b'"flight"' not in raw:
            continue
        doc = loads(raw)
        if doc.get("icao") != hx or (doc.get("dbFlags") or 0) & 13:
            continue
        rows = doc["trace"]
        offset = doc["timestamp"] - epoch
        if not rows or abs(offset) >= 86400:
            continue
        previous = rows[0][3] == "ground"
        for i, row in enumerate(rows):
            ground = row[3] == "ground"
            if ground != previous:
                previous = ground
                event = transition(rows, i, ground)
                if event:
                    cs, icao, kind, second, gap = event
                    ts = int(epoch+offset+second)
                    if epoch <= ts < epoch+86400:
                        results.append((cs, kind, icao, ts, gap, hx))
    return results


def batches(stream, epoch, counts):
    batch = []
    with tarfile.open(fileobj=stream, mode="r|", bufsize=512*1024) as archive:
        for member in archive:
            m = re.fullmatch(r"(?:\./)?traces/[0-9a-f]{2}/trace_full_([0-9a-f]{6})\.json", member.name)
            if not m or not member.isfile():
                continue
            if member.size > 8_000_000:
                raise ValueError("Abnormal member size")
            batch.append((m[1],archive.extractfile(member).read()))
            counts[0] += 1
            if len(batch) == 32:
                yield epoch, batch
                batch = []
    if batch:
        yield epoch, batch
    while stream.read(1024*1024):
        pass


def prepare(day):
    date = dt.date.fromisoformat(day)
    epoch = int(dt.datetime.combine(date,dt.time(),dt.UTC).timestamp())
    folder = ROOT / date.isoformat()
    manifest = json.loads((folder/"verified.json").read_text())
    parts = []
    for asset in manifest["assets"]:
        path = folder / asset["name"]
        if path.parent != folder or path.stat().st_size != asset["size"]:
            raise ValueError("Invalid archive part")
        with path.open("rb") as f:
            if "sha256:"+hashlib.file_digest(f,"sha256").hexdigest()!=asset["digest"]:
                raise ValueError("Checksum mismatch")
        parts.append(path)
    results = []
    pending = deque()
    counts = [0]
    with subprocess.Popen(["cat",*parts], stdout=subprocess.PIPE) as cat, ProcessPoolExecutor(max_workers=4) as pool:
        for batch in batches(cat.stdout, epoch, counts):
            pending.append(pool.submit(process,batch))
            if len(pending) >= 10:
                results.extend(pending.popleft().result())
            if counts[0] % 16000 == 0:
                print(day, counts[0], "traces", len(results), "candidates", flush=True)
        for future in pending:
            results.extend(future.result())
        if cat.wait() != 0:
            raise ValueError("Archive read failed")
    results.sort()
    if counts[0] < 10000 or len(results) < 1000:
        raise ValueError("Too few usable traces, inspect the source")
    tmp = folder/"candidates.tmp"
    tmp.write_text(json.dumps(results,separators=(",",":")))
    tmp.replace(folder/"candidates.json")
    print(day,counts[0],"traces",len(results),"candidates")


if __name__ == "__main__":
    for day in sys.argv[1:]:
        prepare(day)
