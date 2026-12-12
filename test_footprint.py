"""python test_footprint.py"""
from datetime import datetime

import MarketDataFeedV3_pb2 as pb
import footprint as fp

t = int(datetime(2026, 12, 14, 9, 16, tzinfo=fp.IST).timestamp() * 1000)
cl = {}


def feed(ltp, ltq, vtt, bid, ask, ts=t):
    r = pb.FeedResponse()
    m = r.feeds["K"].fullFeed.marketFF
    m.ltpc.ltp, m.ltpc.ltt, m.ltpc.ltq, m.vtt = ltp, ts, ltq, vtt
    q = m.marketLevel.bidAskQuote.add()
    q.bidP, q.askP, q.bidQ, q.askQ = bid, ask, 99999, 99999
    return fp.parse_message(pb.FeedResponse.FromString(r.SerializeToString()), cl)


assert feed(100, 5, 1000, 99.9, 100.1) == []                 # first snapshot = baseline
assert feed(100.1, 50, 1050, 100, 100.2)[0][3:6] == (50, 0, 0)   # at old ask = buy
assert feed(100.0, 10, 1080, 99.9, 100.1)[0][3:6] == (0, 30, 0)  # at old bid = sell
assert feed(100.0, 10, 1080, 99.8, 100.0) == []              # order book change only
cl["K"].reset()
assert feed(101, 5, 9000, 100.9, 101.1) == []                # after reconnect: no dump

rows = [(t // 1000 // 60 * 60, 100.1, 50, 0, 0, 50), (t // 1000 // 60 * 60, 100.0, 0, 80, 0, 0)]
c = fp.build_candles([], rows, 5, 0.1)[0]
assert (c["delta"], c["cum"], c["poc"], c["buy"], c["sell"]) == (-30, -30, 100.0, 50, 80)
assert datetime.fromtimestamp(c["t"], fp.IST).strftime("%H:%M") == "09:15"

con = fp.connect(":memory:")
fp.save(con, [("K", 60, 1.0, 1, 2, 0, 0)] * 2)
assert con.execute("SELECT buy, sell FROM fp").fetchall() == [(2, 4)]
# total includes unknown
u = fp.build_candles([], [(rows[0][0], 100.0, 10, 20, 5, 0)], 5, 0.1)[0]
assert (u["total"], u["unknown"], u["delta"]) == (35, 5, -10)

# diagonal: BUY is compared with SELL one row BELOW (not the same row)
lv = {10: [100, 0, 0], 11: [500, 300, 0], 12: [0, 1500, 0]}
flags, _ = fp.imbalances(lv, 3, 3, 100)
assert flags[11] == (False, True)     # 300 >= 3 x 100
assert flags[12] == (False, True)     # 1500 >= 3 x 500
assert flags[10] == (False, False)    # sell 100 vs buy 300 above

# stacked: 3 rows in a row, a gap breaks it; min qty removes noise
lv = {i: [0, 400, 0] for i in (1, 2, 3, 4, 6, 7)}
assert fp.imbalances(lv, 3, 3, 100)[1] == [("B", 2, 4)]
assert fp.imbalances(lv, 3, 3, 500)[1] == []
lv = {i: [400, 0, 0] for i in (1, 2, 3, 4)}
assert fp.imbalances(lv, 3, 3, 100)[1] == [("S", 1, 3)]
# big trades: last trade = single, rest of the jump = burst
cl.clear()
big = []
def push(vtt, ltq, ltp=1000.0):
    r = pb.FeedResponse()
    m = r.feeds["K"].fullFeed.marketFF
    m.ltpc.ltp, m.ltpc.ltt, m.ltpc.ltq, m.vtt = ltp, t, ltq, vtt
    fp.parse_message(r, cl, big)
push(1000, 1)
push(1050, 5)                       # Rs 50k: too small to store
assert big == []
push(4050, 2000)                    # 3000 new: one trade of 2000 + burst of 1000
assert [(e[3], e[5]) for e in big] == [(2000, 1), (1000, 0)]
ev = [e[1:] for e in big]
assert [e[2] for e in fp.filter_big(ev, 1_500_000, True)] == [2000]
assert len(fp.filter_big(ev, 100_000, False)) == 1
cd = [{"t": fp.bucket(t // 1000, 5)}]
fp.add_big(cd, ev + ev, 5, 1.0)
assert sorted(cd[0]["big"])[1][3:] == [4000, 2]
con = fp.connect(":memory:")
fp.save_big(con, big)
assert con.execute("SELECT COUNT(*) FROM big").fetchone() == (2,)
# session profile: POC and 70% value area
assert fp.value_area({1: 5, 2: 10, 3: 50, 4: 20, 5: 15}, 0.7) == (3, 4, 3)
assert fp.value_area({1: 5, 2: 10, 3: 50, 4: 20, 5: 15}, 0.8) == (3, 5, 3)
day = fp.session_date(rows[0][0])
full = [(m, p, b, s, u, 0) for m, p, b, s, u, _ in rows]
p = fp.session_profile([], full, day, 0.1)
assert (p["total"], p["poc"], p["recorded"]) == (130, 100.0, True)
p = fp.session_profile([{"t": rows[0][0], "l": 10.0, "h": 13.0, "v": 400}], [], day, 1.0)
assert (p["total"], p["recorded"], len(p["levels"])) == (400, False, 4)
assert fp.session_profile([], [], day, 1.0) is None
print("sab tests pass")
