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

FIELDS = json.loads(Path(__file__).with_name("fields.json").read_text())
MAX_MEMBER_BYTES = 8_000_000
MAX_TRACE_BYTES = 96_000_000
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


def airborne(points, idx, arrival):
    """A low runway-aligned track at a trace boundary, never a mid-flight overpass."""
    low = points[idx]
    if not isinstance(low[3], (int, float)) or not -1000 <= low[3] <= 16000:
        return None
    if not 75 <= (low[4] or 0) <= 235 or not all(isinstance(low[k], (float,int)) for k in (1,2,5)):
        return None
    code = nearest(low[1],low[2])
    if code not in FIELDS:
        return None
    elevation, headings = FIELDS[code]
    if not -150 <= low[3]-elevation <= 1000:
        return None
    if not any(abs((h-low[5]+180)%360-180) <= 22 for h in headings):
        return None
    direction = -1 if arrival else 1
    calls, seen, last = set(), 0, low
    # Require a continuous, directed altitude change and a plausible path
    # away from the low point. Reject mixed callsigns and sparse approaches.
    for j in range(idx, -1 if arrival else len(points), direction):
        row = points[j]
        dt_s = direction*(row[0]-low[0])
        if not 0 <= dt_s <= 120 or not isinstance(row[3], (int,float)):
            break
        if j != idx and (points[max(j,j-direction)][6] & 2 or not 0 < direction*(row[0]-last[0]) <= 45):
            break
        if row[3] < last[3]-125 or row[3] < low[3]-125:
            return None
        if not all(isinstance(row[k], (float,int)) for k in (1,2)):
            return None
        name = (row[8] or {}).get("flight")
        if name and name.strip():
            calls.add(name.strip().upper())
        if len(calls)>1:
            return None
        seen += 1
        last = row
        if dt_s >= 15 and seen >= 3 and row[3]-low[3] >= 700:
            north = 111.2 * (row[1]-low[1])
            east = 111.2 * ((row[2]-low[2]+180)%360-180)*math.cos(math.radians(low[1]))
            km = math.hypot(north,east)
            heading = math.degrees(math.atan2(direction*east,direction*north))
            if not 0.027*dt_s <= km <= 0.16*dt_s or abs((heading-low[5]+180)%360-180)>32:
                return None
            if calls:
                break
    if len(calls)!=1 or seen<3 or last[3]-low[3]<700 or direction*(last[0]-low[0])<15:
        return None
    cs = calls.pop()
    if not re.fullmatch(r"[A-Z]{3}[0-9][A-Z0-9]{0,4}", cs):
        return None
    # Use the observed point, with no extrapolation to a touchdown time.
    return cs, code, "arrival" if arrival else "departure", int(low[0]), 1


def movements(rows):
    strong, fallback = [], []
    for i,row in enumerate(rows):
        if row[3] == "ground":
            continue
        for arrival, neighbor in ((False,i-1),(True,i+1)):
            inside = 0 <= neighbor < len(rows)
            if inside and rows[neighbor][3] == "ground":
                event = transition(rows,max(i,neighbor),arrival)
                if event:
                    strong.append((*event,False))
                    continue
            elif inside and abs(row[0]-rows[neighbor][0]) < 300:
                continue
            estimate = airborne(rows,i,arrival)
            if estimate:
                fallback.append((*estimate,True))
    yield from strong
    for candidate in fallback:
        if not any(candidate[:3]==r[:3] and abs(candidate[3]-r[3])<=1800 for r in strong):
            yield candidate


def process(item):
    epoch, batch = item
    results = []
    for hx, data in batch:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            raw = gz.read(MAX_TRACE_BYTES + 1)
        if len(raw) > MAX_TRACE_BYTES:
            raise ValueError("Abnormal trace size")
        if b'"flight"' not in raw:
            continue
        doc = loads(raw)
        if doc.get("icao") != hx or (doc.get("dbFlags") or 0) & 13:
            continue
        rows = doc["trace"]
        offset = doc["timestamp"] - epoch
        if not rows or abs(offset) >= 86400:
            continue
        for cs, icao, kind, second, gap, inferred in movements(rows):
            ts = int(epoch+offset+second)
            if epoch <= ts < epoch+86400:
                results.append((cs,kind,icao,ts,gap,hx,inferred))
    return results


def batches(stream, epoch, counts):
    batch = []
    with tarfile.open(fileobj=stream, mode="r|", bufsize=512*1024) as archive:
        for member in archive:
            m = re.fullmatch(r"(?:\./)?traces/[0-9a-f]{2}/trace_full_([0-9a-f]{6})\.json", member.name)
            if not m or not member.isfile():
                continue
            if member.size > MAX_MEMBER_BYTES:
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
