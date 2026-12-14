# Skyover flight history

Flight movement estimates for the last five completed UTC days. Each release uses
[adsb.lol historical data](https://www.adsb.lol/docs/open-data/historical)
© adsb.lol contributors under [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
The derived database is available under the same license. Airport coordinates are
from [OurAirports](https://ourairports.com/data/) (public domain).

The workflow checks four times a day for new archives, verifies the source asset
checksums and streams compressed traces without extracting tar paths. Raw data
and temporary candidates stay on the hosted runner. Only unambiguous transitions
near an airport with two ground fixes and evidence of climb or descent are kept.
A missing observation says nothing about cancellation. Times are estimates.
Do not use for navigation or operational decisions.

Each day-YYYY-MM-DD release contains summary.ndjson. The first line is a manifest.
The next 128 lines map callsigns to lists of [ICAO airport, seconds after UTC
midnight, signed observation gap in seconds]. Positive means arrival and negative
means departure. The time is the midpoint of the two observations. Select the
line using the low seven bits of FNV-1a of the ASCII callsign. The checksum is
SHA-256 of the UTC date, a newline, and the 128 lines joined with newlines without
a trailing newline. The processor ignores missing archives until the next run.

Run Python 3.12 unit tests with `python3 -m unittest -v`. No downloads are needed.
