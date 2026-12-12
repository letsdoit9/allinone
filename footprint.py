"""Footprint chart logic: Upstox live feed -> buy/sell per price, delta, POC (no UI code here)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(__file__).parent / "footprint.db"
STORE_VALUE = 100_000      # save every trade/burst of Rs 1 lakh+, filter later on screen
IST = timezone(timedelta(hours=5, minutes=30))


# ───────────── Trade classification ─────────────
class TradeClassifier:
    """Turns feed snapshots of ONE instrument into (minute, price, side, qty, exact).

    Quantity = increase in vtt (volume traded today), so only executed trades count.
    Order book quantities are never added. Best bid/ask is used only to decide
    who was aggressive:  trade at/above ask = BUY, at/below bid = SELL.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        """Call after a disconnect so missed volume is not dumped on one price."""
        self.vtt = self.bid = self.ask = self.ltp = None
        self.side = "U"

    def update(self, ltp: float, ltt_ms: int, ltq: int, vtt: int, bid: float, ask: float):
        trade = None
        if ltp and self.vtt is not None and vtt > self.vtt and ltt_ms:
            qty = vtt - self.vtt
            t = datetime.fromtimestamp(ltt_ms / 1000, IST)
            if (t.hour, t.minute) < (9, 15):
                side = "U"                      # pre-open auction: no aggressor
            elif self.ask and ltp >= self.ask:  # compare with quote BEFORE the trade
                side = "B"
            elif self.bid and ltp <= self.bid:
                side = "S"
            elif self.ltp and ltp != self.ltp:  # fallback: uptick / downtick
                side = "B" if ltp > self.ltp else "S"
            else:
                side = self.side
            self.side = side
            minute = int(ltt_ms // 60000) * 60
            trade = (minute, round(ltp, 2), side, qty, qty if qty == ltq else 0)
        if vtt > 0:
            self.vtt = vtt
        if ltp:
            self.ltp = ltp
        if bid:
            self.bid = bid
        if ask:
            self.ask = ask
        return trade


def big_events(key: str, ltt_ms: int, price: float, side: str, qty: int, ltq: int) -> list[tuple]:
    """(key, ts_ms, price, qty, side, single) for large volume in one feed update.

    single=1: the last trade (ltq), one real executed trade.
    single=0: a burst, the rest of the volume since the previous update (may be many trades).
    """
    parts = []
    if 0 < ltq <= qty and ltq * price >= STORE_VALUE:
        parts.append((ltq, 1))
        qty -= ltq
    if qty * price >= STORE_VALUE:
        parts.append((qty, 0))
    return [(key, ltt_ms, price, q, side, single) for q, single in parts]


def parse_message(resp, classifiers: dict, big: list | None = None) -> list[tuple]:
    """FeedResponse -> rows (instrument_key, minute, price, buy, sell, unknown, exact).
    Large trades are appended to `big` if a list is given."""
    rows = []
    for key, feed in resp.feeds.items():
        if feed.WhichOneof("FeedUnion") != "fullFeed":
            continue
        ff = feed.fullFeed
        if ff.WhichOneof("FullFeedUnion") != "marketFF":
            continue  # indices have no traded volume
        m = ff.marketFF
        q = m.marketLevel.bidAskQuote
        bid, ask = (q[0].bidP, q[0].askP) if len(q) else (0.0, 0.0)
        trade = classifiers.setdefault(key, TradeClassifier()).update(
            m.ltpc.ltp, m.ltpc.ltt, m.ltpc.ltq, m.vtt, bid, ask)
        if trade:
            minute, price, side, qty, exact = trade
            if big is not None:
                big += big_events(key, m.ltpc.ltt, price, side, qty, m.ltpc.ltq)
            rows.append((key, minute, price, qty if side == "B" else 0,
                         qty if side == "S" else 0, qty if side == "U" else 0, exact))
    return rows


# ───────────── Storage (1-minute x price) ─────────────
def connect(path=DB_PATH) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS fp(
        key TEXT, minute INTEGER, price REAL,
        buy INTEGER, sell INTEGER, unknown INTEGER, exact INTEGER,
        PRIMARY KEY(key, minute, price))""")
    con.execute("""CREATE TABLE IF NOT EXISTS big(
        key TEXT, ts INTEGER, price REAL, qty INTEGER, side TEXT, single INTEGER)""")
    con.execute("CREATE INDEX IF NOT EXISTS big_key_ts ON big(key, ts)")
    return con


def save(con, rows):
    with con:
        con.executemany("""INSERT INTO fp VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(key, minute, price) DO UPDATE SET buy=buy+excluded.buy,
            sell=sell+excluded.sell, unknown=unknown+excluded.unknown,
            exact=exact+excluded.exact""", rows)


def save_big(con, events):
    with con:
        con.executemany("INSERT INTO big VALUES(?,?,?,?,?,?)", events)


def load_big(key: str, since: int, path=DB_PATH) -> list[tuple]:
    with closing(connect(path)) as con:
        return con.execute("SELECT ts, price, qty, side, single FROM big "
                           "WHERE key=? AND ts>=? ORDER BY ts", (key, since * 1000)).fetchall()


def filter_big(events: list[tuple], min_value: float, bursts: bool) -> list[tuple]:
    return [e for e in events if e[1] * e[2] >= min_value and (bursts or e[4])]


def add_big(candles: list[dict], events: list[tuple], tf: int, row: float):
    """Attach bubbles to candles: [row_price, side, single, total_qty, count]."""
    groups: dict[tuple, list] = {}
    for ts, price, qty, side, single in events:
        key = (bucket(ts // 1000, tf), int(round(price / row, 6)), side, single)
        g = groups.setdefault(key, [0, 0])
        g[0] += qty
        g[1] += 1
    by_time = {c["t"]: c for c in candles}
    for (t, i, side, single), (qty, count) in groups.items():
        if t in by_time:
            by_time[t].setdefault("big", []).append([round(i * row, 2), side, single, qty, count])


def load(key: str, since: int, path=DB_PATH) -> list[tuple]:
    with closing(connect(path)) as con:
        return con.execute("SELECT minute, price, buy, sell, unknown, exact FROM fp "
                           "WHERE key=? AND minute>=? ORDER BY minute", (key, since)).fetchall()


# ───────────── Candles ─────────────
def bucket(ts: int, tf: int) -> int:
    """Start time of the tf-minute candle holding ts. Candles are aligned to 9:15 IST."""
    d = datetime.fromtimestamp(ts, IST)
    start = int(d.replace(hour=9, minute=15, second=0, microsecond=0).timestamp())
    return start + max(0, (ts - start) // (tf * 60)) * tf * 60


def auto_row_size(price: float) -> float:
    for limit, size in ((100, 0.05), (250, 0.1), (500, 0.25), (1000, 0.5),
                        (2500, 1.0), (5000, 2.0), (10000, 5.0)):
        if price < limit:
            return size
    return 10.0


def imbalances(levels: dict, ratio: float, stack: int, min_qty: int):
    """Diagonal and stacked imbalance. levels = {row_index: [sell, buy, unknown]}.

    BUY at a row is compared with SELL one row below, SELL with BUY one row above.
    Rows outside the candle's traded range are not compared.
    Returns ({row_index: (sell_flag, buy_flag)}, [(side, low_index, high_index)]).
    """
    lo, hi = min(levels), max(levels)
    side_qty = lambda i, side: levels[i][side] if i in levels else 0

    def hit(qty, other):
        return qty > 0 and qty >= min_qty and qty >= ratio * other

    flags = {i: (i < hi and hit(v[0], side_qty(i + 1, 1)),
                 i > lo and hit(v[1], side_qty(i - 1, 0))) for i, v in levels.items()}
    stacks = []
    for n, side in enumerate(("S", "B")):
        run = []
        for i in [*sorted(i for i in flags if flags[i][n]), None]:
            if run and i != run[-1] + 1:
                if len(run) >= stack:
                    stacks.append((side, run[0], run[-1]))
                run = []
            run.append(i)
    return flags, stacks


def build_candles(candles: list[dict], rows: list[tuple], tf: int, row: float,
                  ratio: float = 3.0, stack: int = 3, min_qty: int = 100) -> list[dict]:
    """Merge OHLCV candles with recorded footprint rows. Adds cells, delta, CVD, POC, imbalances."""
    out = {c["t"]: dict(c) for c in candles}
    cells: dict[int, dict] = {}
    for minute, price, buy, sell, unk, exact in rows:
        t = bucket(minute, tf)
        c = cells.setdefault(t, {"levels": {}, "exact": 0, "lo": price, "hi": price, "close": price,
                                 "open": price})
        lv = c["levels"].setdefault(int(round(price / row, 6)), [0, 0, 0])
        lv[0] += sell; lv[1] += buy; lv[2] += unk
        c["exact"] += exact
        c["lo"], c["hi"], c["close"] = min(c["lo"], price), max(c["hi"], price), price

    for t, c in cells.items():
        total = sum(sum(v) for v in c["levels"].values())
        k = out.get(t)
        if k is None:  # history API not yet showing this candle
            k = out[t] = {"t": t, "o": c["open"], "h": c["hi"], "l": c["lo"], "c": c["close"], "v": total}
        elif total > k["v"]:  # live candle: API volume lags the feed
            k.update(h=max(k["h"], c["hi"]), l=min(k["l"], c["lo"]), c=c["close"], v=total)
        flags, stacks = imbalances(c["levels"], ratio, stack, min_qty)
        # each level: price, sell, buy, unknown, sell imbalance, buy imbalance
        levels = [[round(i * row, 2), *v, *flags[i]]
                  for i, v in sorted(c["levels"].items(), reverse=True)]
        buy, sell = sum(x[2] for x in levels), sum(x[1] for x in levels)
        k.update(levels=levels, buy=buy, sell=sell, unknown=sum(x[3] for x in levels),
                 total=total, delta=buy - sell,
                 stacks=[[s, round(a * row, 2), round(b * row, 2)] for s, a, b in stacks],
                 poc=max(levels, key=lambda x: x[1] + x[2] + x[3])[0],
                 coverage=min(100, round(100 * total / k["v"])) if k["v"] else 100,
                 exact=round(100 * c["exact"] / total) if total else 0)

    result, cum, day = [], 0, None
    for t in sorted(out):
        k = out[t]
        d = datetime.fromtimestamp(t, IST).date()
        if d != day:
            cum, day = 0, d
        if "delta" in k:
            cum += k["delta"]
            k["cum"] = cum
        k["label"] = datetime.fromtimestamp(t, IST).strftime("%d %b %H:%M")
        result.append(k)
    return result


# ───────────── Session volume profile ─────────────
def session_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


def value_area(levels: dict, share: float) -> tuple[int, int, int]:
    """levels = {row_index: volume}. Returns (poc, vah, val) row indices.

    Starts at the POC and keeps adding the bigger neighbouring row until `share` of volume is inside.
    """
    poc = max(levels, key=levels.get)
    lo = hi = poc
    bottom, top = min(levels), max(levels)
    inside, target = levels[poc], share * sum(levels.values())
    while inside < target and (lo > bottom or hi < top):
        up = levels.get(hi + 1, 0) if hi < top else -1
        down = levels.get(lo - 1, 0) if lo > bottom else -1
        if up >= down:
            hi += 1
            inside += up
        else:
            lo -= 1
            inside += down
    return poc, hi, lo


def session_profile(candles: list[dict], rows: list[tuple], day: str, row: float,
                    share: float = 0.7) -> dict | None:
    """Volume by price for one day. Uses recorded trades; if that day was not recorded,
    spreads each candle's volume evenly over its high-low range (an estimate, no buy/sell)."""
    cells: dict[int, list] = {}      # row index -> [sell, buy, unknown]
    day_candles = [c for c in candles if session_date(c["t"]) == day]
    for minute, price, buy, sell, unk, _ in rows:
        if session_date(minute) == day:
            v = cells.setdefault(int(round(price / row, 6)), [0, 0, 0])
            v[0] += sell
            v[1] += buy
            v[2] += unk
    recorded = bool(cells)
    if not recorded:
        for c in day_candles:
            lo, hi = int(round(c["l"] / row, 6)), int(round(c["h"] / row, 6))
            for i in range(lo, hi + 1):
                cells.setdefault(i, [0, 0, 0])[2] += c["v"] / (hi - lo + 1)
    volume = {i: sum(v) for i, v in cells.items()}
    total = sum(volume.values())
    if not total:
        return None
    poc, vah, val = value_area(volume, share)
    exchange = sum(c["v"] for c in day_candles)
    return {"date": day, "recorded": recorded, "total": round(total),
            "coverage": min(100, round(100 * total / exchange)) if exchange else 100,
            "poc": round(poc * row, 2), "vah": round(vah * row, 2), "val": round(val * row, 2),
            "levels": [[round(i * row, 2), *(round(x) for x in v)] for i, v in sorted(cells.items())]}


# ───────────── Upstox candle history ─────────────
def _get_candles(url: str, token: str) -> list[dict]:
    req = urllib.request.Request(url, headers={
        "Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "nse-scanner"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)["data"]["candles"]
    return [{"t": int(datetime.fromisoformat(x[0]).timestamp()), "o": x[1], "h": x[2],
             "l": x[3], "c": x[4], "v": x[5]} for x in data]


def fetch_past_candles(key: str, token: str, tf: int, days: int) -> list[dict]:
    """Days before today. Upstox allows max 1 month per request for 1-15 minute candles."""
    today = datetime.now(IST).date()
    url = (f"https://api.upstox.com/v3/historical-candle/{urllib.parse.quote(key)}/minutes/{tf}/"
           f"{today - timedelta(days=1)}/{today - timedelta(days=min(days, 28))}")
    return _get_candles(url, token)


def fetch_today_candles(key: str, token: str, tf: int) -> list[dict]:
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{urllib.parse.quote(key)}/minutes/{tf}"
    return _get_candles(url, token)


# ───────────── Live recorder (background thread) ─────────────
class Recorder:
    def __init__(self):
        self._thread = None
        self._stop = threading.Event()
        self.keys: list[str] = []
        self.status, self.error, self.last_msg = "band", "", 0.0

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, token: str, keys: list[str]):
        self.stop()
        self._stop = threading.Event()
        self.keys, self.error, self.status = list(keys), "", "connect ho raha hai"
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run(token, self._stop)), daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self.running:
            self._thread.join(timeout=10)
        self.status = "band"

    async def _run(self, token: str, stop: threading.Event):
        import websockets
        import core
        import MarketDataFeedV3_pb2 as pb

        classifiers: dict[str, TradeClassifier] = {}
        con = connect()
        delay = 1
        while not stop.is_set():
            try:
                uri = await core._authorize_ws(token)
                async with websockets.connect(uri, max_size=None) as ws:
                    await ws.send(json.dumps({"guid": "footprint", "method": "sub", "data": {
                        "mode": "full", "instrumentKeys": self.keys}}).encode())
                    self.status, self.error, delay = "LIVE", "", 1
                    while not stop.is_set():
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=1)
                        except asyncio.TimeoutError:
                            continue
                        resp = pb.FeedResponse()
                        resp.ParseFromString(msg)
                        big = []
                        rows = parse_message(resp, classifiers, big)
                        if rows:
                            save(con, rows)
                        if big:
                            save_big(con, big)
                        self.last_msg = time.time()
            except Exception as e:  # reconnect with backoff
                self.status, self.error = "dobara connect ho raha hai", str(e)[:200]
                for c in classifiers.values():
                    c.reset()
                await asyncio.to_thread(stop.wait, delay)
                delay = min(delay * 2, 30)
        con.close()


# ───────────── Demo data (only to preview the chart) ─────────────
def demo_data(tf: int = 5, n: int = 30):
    import random
    rnd = random.Random(7)
    t0 = int(datetime(2026, 12, 11, 9, 15, tzinfo=IST).timestamp())
    price, candles, rows = 780.0, [], []
    for i in range(n):
        t, o, path = t0 + i * tf * 60, price, []
        drift = rnd.choice((-1, 1))
        for _ in range(40):
            step = rnd.choice((-0.5, 0, 0.5, 0.5 * drift))
            price = round(price + step, 2)
            buy = step > 0 or (step == 0 and rnd.random() > .5)
            q = int(rnd.expovariate(1 / 220)) + 1
            if rnd.random() < .012:         # an occasional big one
                q = rnd.randint(1500, 4000)
            if rnd.random() < .04:          # some trades with no clear side
                rows.append((t, price, 0, 0, q, q // 2))
            else:
                rows.append((t, price, q if buy else 0, 0 if buy else q, 0, q // 2))
            path.append(price)
        candles.append({"t": t, "o": o, "h": max(o, *path), "l": min(o, *path), "c": price,
                        "v": sum(sum(r[2:5]) for r in rows[-40:])})
    return candles, rows


def demo_big(rows):
    """Big trades taken from the demo rows (t, price, buy, sell, unknown, exact)."""
    return [(t * 1000 + n, p, b or s or u, "B" if b else "S" if s else "U", n % 3 != 0)
            for n, (t, p, b, s, u, _) in enumerate(rows) if (b + s + u) * p >= STORE_VALUE]
