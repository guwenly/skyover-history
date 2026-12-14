"""Fetch one immutable production release, verifying every part before use."""
import concurrent.futures
import datetime as dt
import hashlib
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys

ROOT = Path(os.environ["RUNNER_TEMP"]) / "history" if os.getenv("GITHUB_ACTIONS") == "true" else Path(__file__).resolve().parents[2] / ".history"


def fetch(day, release=None):
    date = dt.date.fromisoformat(day)
    if day != date.isoformat() or date >= dt.datetime.now(dt.UTC).date():
        raise ValueError("Expected a completed UTC day")
    tag = f"v{date:%Y.%m.%d}-planes-readsb-prod-0"
    repo = f"adsblol/globe_history_{date.year}"
    folder = ROOT / day
    folder.mkdir(exist_ok=True, parents=True)
    curl = ["curl", "-fLsS", "--proto", "=https", "--retry", "3", "--connect-timeout", "20", "--speed-limit", "1024", "--speed-time", "90"]
    url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    if release is None:
        release = json.loads(subprocess.check_output(curl + [url]))
    if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
        raise ValueError("Unexpected release")
    parts = sorted(release["assets"], key=lambda a: a["name"])
    if not parts or len(parts) > 4:
        raise ValueError("Unexpected number of parts")
    for i, a in enumerate(parts):
        expected = tag + ".tar" + (".a" + chr(97 + i) if len(parts) > 1 else "")
        if a["name"] != expected or not a["digest"].startswith("sha256:") or a["browser_download_url"] != f"https://github.com/{repo}/releases/download/{tag}/{expected}":
            raise ValueError("Unrecognized asset")
    size = sum(a["size"] for a in parts)
    print(day, size, "bytes", flush=True)
    if size > 6_000_000_000 or shutil.disk_usage(folder).free < size + 2_000_000_000:
        raise ValueError("Archive exceeds disk or transfer guard")
    def get(a):
        target = folder / a["name"]
        if not target.exists():
            tmp = target.with_suffix(target.suffix+".partial")
            if not tmp.exists() or tmp.stat().st_size < a["size"]:
                subprocess.run(curl + ["-C", "-", "--max-filesize", str(a["size"]), "-o", str(tmp), a["browser_download_url"]], check=True)
            source = tmp
        else:
            source = target
        with source.open("rb") as f:
            if source.stat().st_size != a["size"] or "sha256:"+hashlib.file_digest(f, "sha256").hexdigest() != a["digest"]:
                raise ValueError(f"Corrupt part {source}")
        if source != target:
            source.replace(target)
        return {k:a[k] for k in ("name", "digest", "size", "browser_download_url")}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        assets = list(workers.map(get, parts))
    (folder/"verified.json").write_text(json.dumps(dict(day=day, tag=tag, assets=assets), indent=2))
    print(day, "verified", flush=True)


if __name__ == "__main__":
    for day in sys.argv[1:]:
        fetch(day)
