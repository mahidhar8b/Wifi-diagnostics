# WiFi Diagnostics

A Windows tool that watches your WiFi over time and tells you **why** it is bad —
not just that it is.

Most tools show you a signal bar or a speed test: a single number, right now,
with no context. This one samples your connection every 30 seconds, stores every
reading, and then tells you in plain English which part of your network is
actually broken and what to do about it.

---

## The problem

"My WiFi is bad" is not one problem. It is at least five, and they all feel
identical while you are using the computer:

1. **Weak radio signal** — you are too far from the router
2. **The router is struggling** — signal is fine, but the router itself is slow
3. **DNS is slow** — everything works, but looking up website names takes forever
4. **The ISP is down** — your WiFi is perfect, the internet beyond it is not
5. **The airwaves are congested** — too many networks fighting over one channel

They need completely different fixes. Moving your desk does nothing if the
problem is your ISP. Rebooting the router does nothing if the problem is
distance. But nothing in Windows tells you which one you have.

**The key idea:** when a message leaves your laptop it travels in steps —
laptop → router → the wider internet. If you time each step *separately*, you
can tell which step is broken.

So every 30 seconds this tool asks three questions at once:

| Measurement | What it isolates |
|---|---|
| Ping the router | The WiFi hop only — nothing else is in the path |
| Ping `1.1.1.1` | That same hop **plus** everything past the router |
| Time a DNS lookup | Name resolution, which happens before any connection |

Comparing the three separates a weak radio from a struggling router from a dead
ISP from slow DNS. Add a scan of nearby networks, and congestion becomes
measurable too.

---

## The dashboard

![The dashboard, showing a diagnosis and ranked fixes](screenshot.png)

*The verdict comes first, the charts below it are the evidence. Network name and
hardware address are replaced with placeholders in this screenshot — a real MAC
address is a physical identifier that public databases map to a location.*

---

## What it actually tells you

The dashboard leads with a verdict, not a graph:

```
WHAT IS WRONG
Your laptop is too far from the router, or there is too much in the way.
The radio link is weak, which explains 24% of the bad samples.

HOW TO FIX IT                              (ranked by how much each explains)
1. Move closer to the router          — weak signal, 23.8% of bad samples
2. Restart the router                 — local link, 14.3% of bad samples
3. Nothing you can do locally         — upstream/ISP, 5.3% of bad samples
```

Every fix comes with exact steps, not hints — the router's real IP address, the
specific channel to switch to, the exact Windows settings screen.

Below the verdict sit the charts that justify it: signal strength, latency to
router vs internet, packet loss, and channel crowding.

---

## Install and run

Requires **Windows** and **Python 3.12 or newer**.

```bash
pip install -r requirements.txt
```

**Terminal 1** — start the logger and leave it running:

```bash
python -m wifidiag.runner
```

**Terminal 2** — start the dashboard:

```bash
python -m wifidiag.web
```

Then open **http://127.0.0.1:5000**.

The dashboard is bound to `127.0.0.1`, meaning this machine only. It lists your
neighbours' network names, so it is deliberately not reachable from the network.

### How long before it says anything useful

The analysis refuses to guess, so some findings need more data than others:

| Finding | Needs |
|---|---|
| Current status, charts | immediately |
| Baseline ("normal for this network") | ~10 samples |
| Signal vs latency correlation | ~2.5 hours |
| Time-of-day patterns | 24 hours across 2+ days |

Until then it says *"not enough data yet"* and tells you exactly what is
missing. That is a deliberate feature, not a limitation — see below.

### Options

```bash
python -m wifidiag.runner --interval 60        # sample less often
python -m wifidiag.runner --no-scan            # skip the nearby-network scan
python -m wifidiag.web --port 8000             # different port
```

---

## How it works

Three pieces that never talk to each other directly — they pass work along
through a single file on disk.

```
┌─────────────┐     ┌──────────────┐     ┌───────────────┐
│   LOGGER    │ ──▶ │   wifi.db    │ ◀── │   DASHBOARD   │
│             │     │              │     │               │
│ every 30s:  │     │  every       │     │  reads it,    │
│ ask Windows │     │  reading     │     │  draws charts,│
│ + send test │     │  ever taken  │     │  writes the   │
│ packets     │     │  (SQLite)    │     │  diagnosis    │
└─────────────┘     └──────────────┘     └───────────────┘
```

**The logger** asks Windows about the radio (via `netsh`), pings the router and
the internet, and times DNS against several servers. One row per sample.

**The database** is a single SQLite file. Roughly 1.6 MB per day.

**The dashboard** is a small Flask app that reads the database and renders the
analysis. It never writes — it opens the database read-only.

They are independent on purpose: **the logger keeps recording whether or not
anyone is looking.** You can close the dashboard for a week and come back to a
week of history. An outage at 3am is exactly the thing you want captured, and it
happens when nobody is watching.

---

## Design decisions

The parts I would want to be asked about.

### Parsing by the shape of a value, not by English words

This was developed on a **Russian-language Windows**, where `netsh` prints
`Канал` instead of `Channel` and `Сигнал` instead of `Signal`. Matching English
words would have produced a tool that works on exactly one kind of machine.

Instead, fields are identified by what their values *look like*: `55%` can only
be signal strength, `802.11ac` can only be a radio type, `5 GHz` can only be a
band. Those look the same in every language. Only where a value is genuinely
ambiguous — a channel is just a bare number — does the code fall back to a list
of translations.

### Not trusting `ping`'s own packet-loss number

When a host is unreachable, Windows `ping` reports:

```
Reply from 192.168.1.9: Destination host unreachable.
Packets: Sent = 4, Received = 4, Lost = 0 (0% loss)
```

**Zero percent loss — when nothing got through.** Four ICMP messages did come
back; they just each said "I couldn't reach it." A tool that read that summary
would log a perfectly healthy network during a total outage.

So loss is computed independently: count only replies carrying a `TTL`, and
compare against how many packets we asked for. There is a test that asserts the
fixture says `Received = 4` *and* that the parser returns `0`.

### Distinguishing "no pattern" from "not enough data"

The analysis reports four states, not two:

| State | Meaning |
|---|---|
| `supported` | Tested, and the data backs it up |
| `tentative` | Passed, but the effect is small |
| `no pattern` | **Tested, and found nothing** |
| `insufficient` | Could not test yet |

"I looked and your signal has nothing to do with your latency" and "I don't have
enough data yet" are opposite statements. The first says *stop moving furniture*.
The second says *keep logging*. Collapsing both into "no problems detected"
lies about one of them.

### Statistical honesty over interesting-looking results

It is easy to write code that always finds a pattern. Guards against that:

- **Correlations run on 5-minute block averages, never raw samples.** Readings
  30 seconds apart largely repeat each other; treating 2,000 of them as 2,000
  independent facts would make almost anything look significant.
- **Rank correlation, not linear**, so a single 2000 ms outlier cannot dominate.
- **Testing 24 hours means 24 chances to be wrong**, so the significance
  threshold is divided by the number of hours actually tested.
- **A constant series is reported as untestable, not as zero correlation.** Your
  neighbours don't move channel, so there is often nothing to correlate — and
  saying "no effect" there would be inventing a result.

### Chart.js vendored, not loaded from a CDN

This is a tool for diagnosing a **broken internet connection**. A `<script>` tag
pointing at a CDN would blank every chart at exactly the moment you need to look
at them. The library is committed to the repo.

### Not counting your own router as interference

A modern router broadcasts several networks from one radio — your main one, a
guest one, sometimes one for smart devices. Each gets its own hardware address,
so a naive scan sees three "networks" where there is one box.

Counting those as congestion would blame your own guest network for your problems
and recommend changing channel to escape yourself. The code detects sibling
radios by their address pattern and excludes them.

### 2.4 GHz channel overlap

2.4 GHz channels are numbered 5 MHz apart but are 20 MHz **wide**, so a network
on channel 2 physically occupies channels 1–4 as well. Counting only exact
matches understates congestion badly. The channel recommendation weighs partial
overlap and only ever suggests 1, 6, or 11 — the three that do not overlap each
other.

---

## Testing

```bash
python -m unittest discover -s tests
```

**221 tests, about 3 seconds, no live WiFi or internet required.**

That last part is the point. The code that *runs* commands is separated from the
code that *parses* their output. Parsing is a pure function — text in, data out —
so it is tested against saved `netsh` and `ping` captures (English and Russian,
with anonymised addresses). The suite passes on a wired desktop with WiFi
switched off.

The tests I am most pleased with are the negative ones. The analysis is fed
**pure random noise under 12 different seeds** and must stay silent every time —
because anything can find a pattern, and the hard part is *not* finding one when
there is nothing there. A companion test proves the noise fixture is large enough
to actually reach the statistics, so those tests cannot pass by quietly claiming
insufficient data.

| File | Tests | Covers |
|---|---:|---|
| `test_diagnosis.py` | 56 | Verdicts, fix advice, channel maths, DNS comparison |
| `test_analysis.py` | 53 | Statistics, event detection, the noise tests |
| `test_parsing.py` | 35 | `netsh` parsing, both languages, malformed input |
| `test_probes.py` | 29 | Ping and route parsing, DNS timing |
| `test_storage.py` | 25 | Schema, migrations, timestamps |
| `test_web.py` | 23 | JSON endpoints, time bucketing |

---

## Limitations

- **Windows only.** Built on `netsh`, which does not exist elsewhere.
- **Signal in dBm is sometimes estimated.** When the driver does not report a
  real RSSI, it is derived from the percentage via `dBm = percent/2 − 100`. The
  code tracks which readings are measured and which are estimated, and marks
  estimates with a `~` in the interface.
- **Counting visible radios is not measuring how busy they are.** A neighbour
  streaming 4K and one sitting idle look identical to a scan.
- **Correlation is not causation.** The analysis can say two things move
  together; it cannot prove one causes the other, and it says so.
- **It cannot explain *why* a router is struggling.** `netsh` does not expose
  retry counts or error rates, so "the local link is the bottleneck" is as
  specific as the available data honestly allows.

---

## Project structure

```
wifidiag/
  shell.py           runs an external command, decodes its output
  netsh.py           the netsh commands (the radio)
  probes.py          ping and DNS timing (the packets)
  dnsprobe.py        raw DNS queries against specific servers
  parsing.py         text in, structured data out — no OS calls, fully testable
  models.py          the shapes of the data
  collector.py       one WiFi sample
  storage.py         SQLite schema and writes
  queries.py         read-only queries
  significance.py    the statistics — is this pattern real, or noise?
  analysis.py        samples in, plain-English findings out
  airwaves.py        channel overlap and band recommendations
  advice.py          turns a diagnosis into exact steps
  runner.py          the background loop
  web/               Flask dashboard — JSON endpoints plus one HTML page
tests/
  samples/           saved netsh/ping/route output, anonymised
```

---

## Built with

- **Python standard library** for everything except the dashboard
- **Flask** — the only installed dependency
- **Chart.js** — vendored locally
- **SQLite** — via Python's built-in `sqlite3`

No build step, no framework on the front end, no external services.

---

## License

MIT — see [LICENSE](LICENSE).
