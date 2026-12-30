# Processync

A companion worker for [SoulSync](https://github.com/Nezreka/SoulSync).

A household running SoulSync usually has other computers sitting idle —
a kid's PC after bedtime, a laptop on the charger. Processync runs on
those machines. It pairs to your SoulSync server once, and whenever its
machine is idle it takes heavy background work off the server's hands.

## Job types

- **song analysis** — BPM, key, waveform, mix points and the sonic
  fingerprint of a track;
- **loudness** — a track's integrated loudness and true peak (ffmpeg's
  ebur128, the measurement SoulSync's ReplayGain is derived from; the
  server works out the gains);
- **markers** — audio fingerprints (head, tail, and the whole track
  when a job asks for recaps) plus the credits scan of the picture, for
  intro / recap / credits detection;
- **thumbnails** — the seek-preview sheets (one 320-wide picture every
  10 seconds, tiled 10×10), uploaded sheet by sheet;
- **Hear fingerprints**: what SoulSync's Hear recognises a playing song
  by. A song is a second or two of work, so several go side by side (half
  the cores, 8 at most). They end up in the server's MetaSync.

Every kind gets its share of this machine's time, so a big music library
doesn't keep the films waiting. The server keeps handing out work while
somebody watches something there: taking it over is the point.

Analysis, loudness and Hear pull the file to a temp file (audio is small).
Markers and thumbnails never hold the file at all: ffmpeg reads it
through a short-lived loopback proxy the worker runs for that one job,
which fetches the bytes (range by range, as ffmpeg asks) from the
paired server.

Markers jobs come in two fingerprint flavours. The built-in `soulsync`
algorithm needs nothing extra. A job that asks for `chromaprint` only
goes to workers that have **fpcalc** installed (the worker reports
whether it has one in its capabilities); a worker without fpcalc asked
for chromaprint anyway fails the job fast rather than quietly
substituting the other algorithm — fingerprints only ever compare
against the same algorithm.

The server stays the only brain. A worker claims one job at a time
(or a handful of fingerprints), pulls the bytes it needs from the server, does the math, and hands the
answers back for the server to check and store. Workers **hold
nothing**: no library paths, no database, no media files left behind —
a job's temp file is deleted the moment the job ends, however it ends.

A worker is a good guest on its own machine:

- heavy work starts only after the machine has sat untouched
  (10 minutes by default) with a quiet CPU;
- any keyboard/mouse activity while a job runs **yields the job**
  within seconds — it goes back on the server's pile;
- no heavy work on battery by default;
- the machine's owner can pause it (an hour, a day, until resumed)
  from the command line or the local status page, and the owner's
  settings outrank the server's.

## Install

Processync needs Python 3.11+ and `ffmpeg` on the PATH. `fpcalc`
(chromaprint) is optional — see the markers note under Job types.

Fedora's own ffmpeg can't read H.265 films. A worker with one is only
given the films it can read; for all of them, install the full ffmpeg
from [RPM Fusion](https://rpmfusion.org/Howto/Multimedia):
`sudo dnf swap ffmpeg-free ffmpeg --allowerasing`.

### Any OS (Windows, macOS, Linux)

```sh
pip install .            # from a checkout of this repo
# or, once published: pip install processync
```

On Windows, install Python from python.org and ffmpeg from
ffmpeg.org (or `winget install ffmpeg`), then the same command.
On macOS: `brew install ffmpeg`, then the same command.

### Docker (the primary channel)

```sh
docker build -t processync .
```

## Pair

Pairing gives the worker an identity at your server. It does **not**
switch the worker on.

```sh
processync pair --server http://192.168.1.10:8008
```

The worker prints a short code and its fingerprint. On the server, go
to **Settings → Workers**, find the worker in the pending list, check
the fingerprint matches, and approve it. Then, when you're ready, flip that worker's
toggle on — until then it heartbeats slowly and claims nothing.

In Docker, pair once against the data volume:

```sh
docker run --rm -it -v processync-data:/data \
    -e PROCESSYNC_SERVER=http://192.168.1.10:8008 processync pair
```

## Run

```sh
processync run
```

or with compose (edit `PROCESSYNC_SERVER` in `docker-compose.yml`
first, and pair as shown there):

```sh
docker compose up -d
```

While it runs, the status page is at **http://127.0.0.1:8799** —
current state, the job in flight, counts, and the pause buttons.

Before its first job the worker runs a made-up song through the
analysis. If that fails it says why in the log and on the status page
and asks the server for nothing.

## Update

```sh
git pull
pip install .                # in the environment it was installed in
# or: docker compose up -d --build
```

Then restart `processync run`. The pairing stays.

## Day-to-day commands

```sh
processync status            # identity, server, pairing and pause state
processync pause             # pause for an hour
processync pause --hours 24  # pause for a day
processync pause --indefinite
processync resume
```

## Configuration

State lives in `~/.processync` (or `$PROCESSYNC_HOME`): the worker's
key (mode 0600 — back it up if you care about keeping the pairing),
`config.json`, and the pause file. Settings in `config.json`, each
also settable by env var:

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `server_url` | `PROCESSYNC_SERVER` | — | set by pairing |
| `idle_minutes` | `PROCESSYNC_IDLE_MINUTES` | 10 | untouched this long before heavy work |
| `cpu_max_percent` | `PROCESSYNC_CPU_MAX_PERCENT` | 35 | busier than this, no new heavy work |
| `allow_unknown_idle` | `PROCESSYNC_ALLOW_UNKNOWN_IDLE` | false | for a computer nobody sits at: start as soon as the CPU is quiet, with no ten minutes of watching first |
| `allow_on_battery` | `PROCESSYNC_ALLOW_ON_BATTERY` | false | heavy work on battery |
| `keep_awake` | `PROCESSYNC_KEEP_AWAKE` | true | no automatic sleep while there's work |
| `status_port` | `PROCESSYNC_STATUS_PORT` | 8799 | the status page port (127.0.0.1) |
| `hear_at_once` | `PROCESSYNC_HEAR_AT_ONCE` | 0 | songs fingerprinted side by side (0 = half the cores) |
| — | `PROCESSYNC_ANALYSIS_MEMORY_MB` | 2048 | the analysis child's memory cap (0 = off) |
| — | `PROCESSYNC_FFMPEG` | — | path to ffmpeg, when not on the PATH |

Most Linux desktops can't say how long nobody touched them. There
Processync watches the CPU for `idle_minutes` instead, its own work left
out, before it starts.

A computer that goes to sleep does no work, so while there's some,
Processync asks it not to: on Windows, macOS, KDE and GNOME. The screen
still turns off, putting it to sleep by hand still works, and on battery,
paused or with nothing to do it sleeps as always. `PROCESSYNC_KEEP_AWAKE=0`
leaves that to the computer. On any other desktop switch automatic sleep
off in the power settings.

## How it works

The worker signs every request with its own Ed25519 key, using the
same canonical request string SoulSync itself uses
(`processync/identity.py`). The server can revoke a worker with one
click; a revoked worker's signatures verify against nothing.

Song analysis is SoulSync's own code, mirrored into
`processync/analysis/` from the SoulSync repo — see
`processync/analysis/PROVENANCE.md` for the source commit and the
refresh rule. It runs in a child process over a line protocol, so a
crash, a hang, or a yield costs one song, never the worker. The
loudness, markers and thumbnails handlers are likewise SoulSync's own
code (same provenance file), run as tracked ffmpeg subprocesses the
local governor can kill mid-job when the machine is wanted back.

One honest residual in that proxy design: the loopback proxy's
unguessable per-job token is part of the URL ffmpeg is handed, so it
appears in ffmpeg's command line — visible in `/proc/<pid>/cmdline`
to other processes running as the same user on that machine. The
token is minted per job, opens exactly that job's one input file,
answers on loopback only, and dies with the job (a yield now waits
for the job's work thread — and with it the proxy — to actually
finish). On a same-user household machine that exposure is accepted;
it is recorded here so it is a documented residual, not a surprise.

## Development

```sh
~/games-test-venv/bin/python -m pytest   # or any venv with the deps
ruff check .
python -m compileall processync
```

The test suite runs against a stub server implementing the wire
protocol — no SoulSync needed.
