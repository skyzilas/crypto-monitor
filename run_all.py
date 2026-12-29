#!/usr/bin/env python3
"""Unified cloud runner for the crypto watchers. Stdlib only, no AI.

Runs, once per invocation (GitHub Actions calls it every 5 minutes):
  1. early   - early crypto signals: flat-price OI/volume build-up, compression/breakout LONG,
               breakdown SHORT after a pump (same rules as early-watch)
  2. watch   - watchlist coins (watchlist.json), e.g. RIVERUSDT LONG pullback / breakout
  3. solana  - Solana memecoin radar (RugCheck, no danger risks, holder filter)
  4. runners - 2-3 month old SOL/BSC/ETH/Base coins before a bull run

Posts to the webhook ONLY on a real signal. URL and secret come from the environment:
  WEBHOOK_URL, WEBHOOK_SECRET   (sent as "Authorization: Bearer <secret>", same as the local scripts)

Usage:
  python3 run_all.py --dry-run          run everything, print what would be sent, do not POST, do not save state
  python3 run_all.py                    live run, saves state.json
  python3 run_all.py --only early,watch
  python3 run_all.py --exchange gate    force one exchange (auto|bybit|gate|okx)
"""
import re, json, math, threading
from concurrent.futures import ThreadPoolExecutor
import os, sys, time, statistics as st, urllib.request, urllib.error
import datetime as dt
from zoneinfo import ZoneInfo

import market
import pump_det
import tg_send

VIL = ZoneInfo("Europe/Vilnius")
BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state.json")
WATCHLIST = os.path.join(BASE, "watchlist.json")
DRY = "--dry-run" in sys.argv

STABLES = {"USDC", "USDE", "FDUSD", "DAI", "TUSD", "USDD", "PYUSD", "USD1", "BUSD", "EURC",
           "RLUSD", "USDP", "FRAX", "GHO", "USTC", "SUSDE", "USDG", "BFUSD", "XUSD", "USDS"}
NON_CRYPTO = {"stock", "ETF", "commodity", "forex", "stocks", "indices", "metals", "commodities", "premarket", "noncrypto"}

EARLY = {
    "window_start_h": 0, "window_end_h": 0,
    "min_turnover": 5_000_000, "max_spread": 0.003, "shortlist": 15,
    "oi_1h_pct": 3.5, "oi_2h_pct": 4.5, "vol_ratio_20m": 2.5, "vol_ratio_1h": 3.0,
    "near_level_pct": 1.5, "bb_squeeze_rank": 0.10, "funding_extreme": 0.0003,
    "lsr_long_crowded": 0.68, "lsr_short_crowded": 0.40,
    "max_abs_15m_pct": 1.5, "max_abs_1h_pct": 3.0, "min_indicators": 3,
    "cooldown_h": 4, "setup_memory_h": 12, "max_alerts_per_day": 6, "max_alerts_per_cycle": 2,
    "fetch_account_ratio": True,
    "pump_enabled": True, "pump_min_turnover": 200_000, "pump_min_turn_1h": 8000,
    "pump_start_h": 0, "pump_end_h": 0, "pump_kline_limit": 1000, "pump_max_fetch": 100,
    "pump_time_budget_s": 200, "pump_max_alerts_per_day": 8, "pump_early_until_h": 16,
    "pump_max_early_day": 6, "pump_reserve_short": 2, "pump_max_per_cycle": 2, "pump_cooldown_h": 4,
}

SOL = {
    "pages": [3, 4, 5, 6, 7, 8, 9, 10],   # wider than the local 6..10 because cloud runs are ~5-15 min apart
    "age_min": 3.0, "age_max": 30.0,       # local radar uses 3..5 min with a 60 s cycle
    "min_reserve": 10000.0, "min_buyers": 100,
    "min_holders": 300,                   # local radar rule (owner floor is 50 unique wallets)
    "max_token_age_min": 45.0,
    "min_buy_sell_ratio": 1.5,
    "max_alerts_per_hour": 6,
    "start_h": 0, "end_h": 0,
    "rc_max_per_run": 8,
}

RUN = {
    "networks": ["solana", "bsc", "eth", "base"],
    "pages": 10,
    "age_min_d": 55, "age_max_d": 100,
    "min_liquidity": 30000.0, "min_volume_24h": 50000.0,
    "min_holders": 50,
    "max_h24_change": 60.0, "min_h24_change": -35.0,
    "max_fdv": 60_000_000.0,
    "every_h": 6,
    "max_alerts": 3,
    "cooldown_d": 7,
}

report = {"errors": [], "checked": {}, "would_send": [], "sent": []}


def log(msg):
    print(f"{dt.datetime.now(VIL):%Y-%m-%d %H:%M:%S} {'[dry] ' if DRY else ''}{msg}", flush=True)


def load_json(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, p)


_f = market._f


def fmt_price(p):
    if p >= 100:
        return round(p, 2)
    if p >= 1:
        return round(p, 4)
    return float(f"{p:.6g}")


def lt(x, d=1):
    return f"{x:.{d}f}".replace(".", ",")


def post(payload):
    """POST JSON to the webhook with Bearer auth. Never logs the secret."""
    url = os.environ.get("WEBHOOK_URL", "").strip()
    secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not url or not secret:
        log("WEBHOOK_URL or WEBHOOK_SECRET missing; alert not sent")
        return False
    label = payload.get("symbol")
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + secret,
            "User-Agent": "cloud-monitor",
        })
        with urllib.request.urlopen(req, timeout=20) as r:
            log(f"POST {label} -> HTTP {r.status}")
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        log(f"POST {label} failed HTTP {e.code}")
    except Exception as e:
        log(f"POST {label} failed {type(e).__name__}")
    finally:
        secret = None
    return False


def emit(payload, dry):
    if dry or DRY:
        print("DRY-RUN would POST: " + json.dumps(payload, ensure_ascii=False))
        report["would_send"].append(payload.get("symbol"))
        return True
    ok = tg_send.deliver(lambda: tg_send.cloud_message(payload), lambda: post(payload), log=log)
    if ok:
        report["sent"].append(payload.get("symbol"))
    return ok


def base_of(sym):
    b = sym[:-4]
    for p in ("1000000", "10000", "1000"):
        if b.startswith(p) and len(b) > len(p):
            b = b[len(p):]
    return b


def closed_only(k, now_ms, step=300000):
    return [r for r in k if r[0] + step <= now_ms]


def in_hours(start, end, now=None):
    if start == 0 and end == 0:
        return True
    h = (now or dt.datetime.now(VIL)).hour
    return start <= h < end


# ---------------------------------------------------------------- early signals
def bbw(c, i, n=20):
    w = c[i - n + 1:i + 1]
    m = sum(w) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in w) / n)
    return 4 * sd / m if m else 0


def evaluate(sym, k, oi, lsr, funding, P):
    if len(k) < 300:
        return None, "few candles"
    i = len(k) - 1
    c = [r[4] for r in k]
    ts = k[i][0]
    px = c[i]
    ch15 = (px / c[i - 3] - 1) * 100
    ch1h = (px / c[i - 12] - 1) * 100
    if abs(ch15) >= P["max_abs_15m_pct"] or abs(ch1h) >= P["max_abs_1h_pct"]:
        return None, f"already moved 15m {ch15:+.2f} 1h {ch1h:+.2f}"
    o_ts = ts - (ts % 900000)
    o0 = oi.get(o_ts)
    if o0 is None and oi:
        ks = [t for t in oi if o_ts - 1800000 <= t <= o_ts]
        if ks:
            o_ts = max(ks); o0 = oi[o_ts]

    def oich(n):
        o1 = oi.get(o_ts - n * 900000)
        return (o0 / o1 - 1) * 100 if o0 and o1 else None
    oi1h, oi2h = oich(4), oich(8)
    oi_ok = (oi1h is not None and oi1h >= P["oi_1h_pct"]) or (oi2h is not None and oi2h >= P["oi_2h_pct"])
    base = st.median([r[6] for r in k[i - 51:i - 3]])
    vr4 = sum(r[6] for r in k[i - 3:i + 1]) / (4 * base) if base else 0
    b2 = st.median([r[6] for r in k[i - 60:i - 12]])
    v1h = sum(r[6] for r in k[i - 11:i + 1]) / (12 * b2) if b2 else 0
    vol_ok = vr4 >= P["vol_ratio_20m"] or v1h >= P["vol_ratio_1h"]
    w = bbw(c, i)
    ws = [bbw(c, j) for j in range(i - 72, i + 1)]
    bb = sum(1 for v in ws if v <= w) / len(ws)
    squeeze = bb <= P["bb_squeeze_rank"]
    hi24 = max(r[2] for r in k[i - 288:i - 3])
    lo24 = min(r[3] for r in k[i - 288:i - 3])
    dhi = (hi24 / px - 1) * 100
    dlo = (px / lo24 - 1) * 100
    hh2 = max(r[2] for r in k[i - 23:i + 1])
    ll2 = min(r[3] for r in k[i - 23:i + 1])
    dbg = f"c15 {ch15:+.2f} c1h {ch1h:+.2f} oi1h {None if oi1h is None else round(oi1h, 1)} vr4 {vr4:.1f} v1h {v1h:.1f} dHi {dhi:.2f} dLo {dlo:.2f}"
    if not (oi_ok and vol_ok):
        return None, dbg
    for dr in ("LONG", "SHORT"):
        up = dr == "LONG"
        near = (0 <= dhi <= P["near_level_pct"]) if up else (0 <= dlo <= P["near_level_pct"])
        if not near:
            continue
        rs = []
        if oi1h is not None and oi1h >= P["oi_1h_pct"]:
            rs.append(f"atviros pozicijos +{lt(oi1h)} % per 1 h, kaina nejuda")
        else:
            rs.append(f"atviros pozicijos +{lt(oi2h)} % per 2 h, kaina nejuda")
        if vr4 >= P["vol_ratio_20m"]:
            rs.append(f"apyvarta ×{lt(vr4)} per 20 min, kaina dar diapazone")
        else:
            rs.append(f"apyvarta ×{lt(v1h)} per 1 h, kaina dar diapazone")
        rs.append(f"kaina {lt(dhi)} % žemiau 24 h maksimumo {fmt_price(hi24)}" if up
                  else f"kaina {lt(dlo)} % virš 24 h minimumo {fmt_price(lo24)}")
        if squeeze:
            rs.append("Bollinger juostos susiaurėjusios (squeeze)")
        if funding is not None:
            if up and funding <= -P["funding_extreme"]:
                rs.append(f"funding {lt(funding * 100, 3)} % (short perpildyti)")
            if not up and funding >= P["funding_extreme"]:
                rs.append(f"funding +{lt(funding * 100, 3)} % (long perpildyti)")
        if lsr is not None:
            if up and lsr <= P["lsr_short_crowded"]:
                rs.append(f"long sąskaitų tik {lsr * 100:.0f} %")
            if not up and lsr >= P["lsr_long_crowded"]:
                rs.append(f"long sąskaitų {lsr * 100:.0f} %")
        if len(rs) >= P["min_indicators"]:
            return {"symbol": sym, "direction": dr, "price": fmt_price(px),
                    "price_change_15m_pct": round(ch15, 2), "price_change_1h_pct": round(ch1h, 2),
                    "reasons": rs, "invalidation": fmt_price(ll2 if up else hh2),
                    "n": len(rs), "level": hi24 if up else lo24}, dbg
    return None, dbg


def universe(tick, ins, P):
    uni = []
    for t in tick:
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        if ins and (sym not in ins or ins.get(sym) in NON_CRYPTO):
            continue
        if base_of(sym) in STABLES:
            continue
        if (_f(t.get("turnover24h"), 0) or 0) < P["min_turnover"]:
            continue
        bid, ask = _f(t.get("bid1Price")), _f(t.get("ask1Price"))
        if bid and ask and bid > 0 and (ask - bid) / bid > P["max_spread"]:
            continue
        last = _f(t["lastPrice"])
        if not last:
            continue
        hi, lo = _f(t.get("highPrice24h")), _f(t.get("lowPrice24h"))
        p1 = _f(t.get("prevPrice1h"))
        t["_last"] = last
        t["_ch1"] = (last / p1 - 1) * 100 if p1 else None
        t["_dhi"] = (hi / last - 1) * 100 if hi else 99
        t["_dlo"] = (last / lo - 1) * 100 if lo else 99
        t["_oi"] = _f(t.get("openInterest"))
        t["_fund"] = _f(t.get("fundingRate"))
        uni.append(t)
    return uni


def prefilter(uni, state, P, now):
    hist = state.setdefault("oi_snap", {})
    scored = []
    for t in uni:
        sym = t["symbol"]
        h = hist.setdefault(sym, [])
        if t["_oi"]:
            h.append([round(now), t["_oi"]])
        h[:] = [x for x in h if now - x[0] <= 3 * 3600]
        oi_rise = None
        old = [x for x in h if 2700 <= now - x[0] <= 5400]
        if old and t["_oi"]:
            ref = min(old, key=lambda x: abs(now - x[0] - 3600))
            if ref[1]:
                oi_rise = (t["_oi"] / ref[1] - 1) * 100
        near = min(t["_dhi"], t["_dlo"])
        if t["_ch1"] is not None and abs(t["_ch1"]) >= P["max_abs_1h_pct"] + 0.5:
            continue
        score = 0.0
        if near <= P["near_level_pct"] + 1.0:
            score += 2 + (P["near_level_pct"] + 1.0 - near)
        if oi_rise is not None and oi_rise >= 2.0:
            score += 2 + min(oi_rise, 10) / 5
        if t["_fund"] is not None and abs(t["_fund"]) >= P["funding_extreme"]:
            score += 0.5
        if score > 0:
            scored.append((score, sym, t))
    scored.sort(key=lambda x: -x[0])
    live = {t["symbol"] for t in uni}
    for s in [s for s in hist if s not in live]:
        del hist[s]
    return [(s, t) for _, s, t in scored[:P["shortlist"]]]


def noise_filter(sig, state, P, now):
    key = f"{sig['symbol']}|{sig['direction']}"
    day = dt.datetime.now(VIL).strftime("%Y-%m-%d")
    if state.get("day") != day:
        state["day"] = day
        state["day_count"] = 0
    if state.get("day_count", 0) >= P["max_alerts_per_day"]:
        return "dienos limitas"
    a = state.setdefault("alerts", {}).get(key)
    if a:
        if now - a["time"] < P["cooldown_h"] * 3600:
            return "cooldown"
        if now - a["time"] < P["setup_memory_h"] * 3600 and a.get("level") and abs(sig["level"] / a["level"] - 1) < 0.01:
            return "tas pats setup"
    return None


def pump_shortlist(tick, ins, P):
    out = []
    for t in tick:
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        if ins and (sym not in ins or ins.get(sym) in NON_CRYPTO):
            continue
        if base_of(sym) in STABLES:
            continue
        turn = _f(t.get("turnover24h"), 0) or 0
        if turn < P["pump_min_turnover"]:
            continue
        bid, ask = _f(t.get("bid1Price")), _f(t.get("ask1Price"))
        if bid and ask and bid > 0 and (ask - bid) / bid > P["max_spread"]:
            continue
        last, hi = _f(t.get("lastPrice")), _f(t.get("highPrice24h"))
        if not last or not hi:
            continue
        ch24 = (_f(t.get("price24hPcnt"), 0) or 0) * 100
        dd = (1 - last / hi) * 100
        p1 = _f(t.get("prevPrice1h"))
        if p1:
            ch1 = (last / p1 - 1) * 100
            lng = ch1 >= 1.0 and 2.0 <= ch24 < 12.0 and dd <= 3.0
            sht = ch1 <= -0.4 and 3.0 <= dd <= 8.5
            rank = abs(ch1)
        else:
            # exchange without 1h change in tickers: wider gate, 1h change checked on candles below
            lng = 1.0 <= ch24 < 12.0 and dd <= 3.0
            sht = 3.0 <= dd <= 8.5
            rank = turn / 1e6
        if lng or sht:
            out.append((rank, sym, lng, p1 is None))
    out.sort(key=lambda x: -x[0])
    return [(s, lng, loose) for _, s, lng, loose in out[:P["pump_max_fetch"]]], len(out)


def pump_reasons(sig):
    setup = sig["setup"]
    if setup == "compression":
        return [f"kaina ilgai stovėjo siaurame diapazone (MA7/14/28 susispaudę), dabar proveržis virš {fmt_price(sig['level'])}",
                f"apyvarta ×{lt(sig['vr4'])} per 20 min", f"per 24 h {lt(sig['ch24'])} % – judesys tik prasideda"]
    if setup == "breakout":
        rs = [f"šviežias proveržis virš 24 h maksimumo {fmt_price(sig['level'])} su apyvarta ×{lt(sig['vr4'])}",
              f"per 24 h {lt(sig['ch24'])} % – judesys tik prasideda"]
        if sig.get("oi1h") is not None:
            rs.append(f"atviros pozicijos {lt(sig['oi1h'])} % per 1 h")
        return rs
    return [f"po pakilimo kaina krenta nuo viršūnės {fmt_price(sig.get('peak', 0))}: -{lt(sig.get('drop', 0))} %",
            "kaina nukrito žemiau MA7 (2 h) ir artimiausios atramos",
            f"apyvarta ×{lt(sig['vr4'])} per 20 min"]


def pump_filter(sig, state, P, now, hour):
    key = f"{sig['symbol']}|{sig['direction']}"
    day = dt.datetime.now(VIL).strftime("%Y-%m-%d")
    if state.get("day") != day:
        state["day"] = day
        state["day_count"] = 0
        state["pump_early_count"] = 0
    if state.get("pump_day") != day:
        state["pump_day"] = day
        state["pump_early_count"] = 0
    n = state.get("day_count", 0)
    cap = P["pump_max_alerts_per_day"]
    if n >= cap:
        return "dienos limitas"
    if hour < P["pump_early_until_h"] and state.get("pump_early_count", 0) >= P["pump_max_early_day"]:
        return "ankstyvos dienos dalies limitas"
    if sig["direction"] == "LONG" and n >= cap - P["pump_reserve_short"]:
        return "paskutiniai dienos langai palikti SHORT"
    a = state.setdefault("alerts", {}).get(key)
    if a and now - a["time"] < P["pump_cooldown_h"] * 3600:
        return "cooldown"
    return None


def run_early(ex, state, dry):
    P = dict(EARLY)
    t0 = time.time()
    now_ms = int(t0 * 1000)
    now_dt = dt.datetime.now(VIL)
    flat_on = in_hours(P["window_start_h"], P["window_end_h"], now_dt)
    pump_on = P["pump_enabled"] and in_hours(P["pump_start_h"], P["pump_end_h"], now_dt)
    if not (flat_on or pump_on):
        log("early: outside window")
        report["checked"]["early"] = 0
        return
    tick = getattr(ex, "_tickers_cache", None) or ex.tickers()
    cache = state.get("instruments") or {}
    if cache.get("ex") == ex.name and time.time() - cache.get("time", 0) < 86400:
        ins = cache["map"]
    else:
        try:
            ins = ex.instruments()
            state["instruments"] = {"ex": ex.name, "time": time.time(), "map": ins}
        except Exception as e:
            ins = cache.get("map", {}) if cache.get("ex") == ex.name else {}
            report["errors"].append(f"instruments {type(e).__name__}")
    uni = universe(tick, ins, P)
    short = prefilter(uni, state, P, t0) if flat_on else []
    results, errors, checked = [], [], 0
    for sym, t in short:
        try:
            k = closed_only(ex.klines5(sym, 400), now_ms)
            oi = ex.oi15(sym)
            checked += 1
            fund = t["_fund"]
            if fund is None and hasattr(ex, "funding"):
                try:
                    fund = ex.funding(sym)
                except Exception:
                    fund = None
            sig, dbg = evaluate(sym, k, oi, None, fund, P)
            if sig and P["fetch_account_ratio"]:
                try:
                    sig, dbg = evaluate(sym, k, oi, ex.account_ratio(sym), fund, P)
                except Exception:
                    pass
            if sig:
                results.append(sig)
            log(f"  {sym}: {'SIGNAL ' + sig['direction'] if sig else '-'} {dbg}")
        except Exception as e:
            errors.append(f"{sym}: {type(e).__name__}")
        time.sleep(0.08)
    sent = []
    for sig in sorted(results, key=lambda s: -s["n"]):
        why = noise_filter(sig, state, P, t0)
        if why:
            log(f"  skip {sig['symbol']} {sig['direction']}: {why}")
            continue
        if len(sent) >= P["max_alerts_per_cycle"]:
            continue
        payload = {"kind": "early_signal", **{k2: sig[k2] for k2 in (
            "symbol", "direction", "price", "price_change_15m_pct", "price_change_1h_pct", "reasons", "invalidation")},
            "exchange": ex.name,
            "note": "Ankstyvas signalas: ženklai prieš galimą judėjimą, kaina dar mažai pasikeitusi. Ne investicinis patarimas."}
        if emit(payload, dry):
            sent.append(sig)
            state.setdefault("alerts", {})[f"{sig['symbol']}|{sig['direction']}"] = {"time": t0, "level": sig["level"], "price": sig["price"]}
            state["day_count"] = state.get("day_count", 0) + 1
    p_found, p_checked, p_total, p_sent = [], 0, 0, 0
    if pump_on:
        shortlist, p_total = pump_shortlist(tick, ins, P)
        dp = dict(pump_det.DEFAULT)
        dp["min_turn_1h"] = P["pump_min_turn_1h"]
        # Prefetch candles in parallel: fallback exchanges (Gate) answer slower and their
        # ticker gate is wider, so a serial scan would run out of time.
        pre = {}
        def _fetch(sym):
            try:
                return sym, ex.klines5(sym, P["pump_kline_limit"]), None
            except Exception as e:
                return sym, None, type(e).__name__
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_fetch, s_) for s_, _, _ in shortlist]
            for fu in futs:
                sym_, kk, err_ = fu.result()
                pre[sym_] = (kk, err_)
        for sym, lng, loose in shortlist:
            if time.time() - t0 > P["pump_time_budget_s"]:
                errors.append("pump time budget")
                break
            try:
                kk, err_ = pre.get(sym, (None, "missing"))
                if kk is None:
                    raise RuntimeError(err_ or "no candles")
                k = closed_only(kk, now_ms)
                p_checked += 1
                if len(k) < 320:
                    continue
                if loose:
                    i = len(k) - 1
                    ch1 = (k[i][4] / k[i - 12][4] - 1) * 100
                    ch24 = (k[i][4] / k[i - 288][4] - 1) * 100
                    hi = max(r[2] for r in k[i - 288:i + 1])
                    dd = (1 - k[i][4] / hi) * 100
                    if not ((ch1 >= 1.0 and 2.0 <= ch24 < 12.0 and dd <= 3.0) or (ch1 <= -0.4 and 3.0 <= dd <= 8.5)):
                        continue
                oi = {}
                if lng:
                    try:
                        oi = ex.oi15(sym)
                    except Exception:
                        oi = {}
                i = len(k) - 1
                for sig in pump_det.detect(sym, k, i, oi, dp):
                    px = k[i][4]
                    p_found.append({
                        "symbol": sym, "direction": sig["direction"], "price": fmt_price(px),
                        "price_change_15m_pct": round((px / k[i - 3][4] - 1) * 100, 2),
                        "price_change_1h_pct": round((px / k[i - 12][4] - 1) * 100, 2),
                        "reasons": pump_reasons(sig), "invalidation": fmt_price(sig["invalidation"]),
                        "level": sig["level"], "vr4": sig["vr4"], "setup": sig["setup"]})
                    log(f"  pump {sym}: SIGNAL {sig['direction']} {sig['setup']} px {fmt_price(px)}")
            except Exception as e:
                errors.append(f"pump {sym}: {type(e).__name__}")
            time.sleep(0.05)
        already = {f"{x['symbol']}|{x['direction']}" for x in sent}
        for sig in sorted(p_found, key=lambda s: -s["vr4"]):
            if f"{sig['symbol']}|{sig['direction']}" in already:
                continue
            why = pump_filter(sig, state, P, t0, now_dt.hour)
            if why:
                log(f"  pump skip {sig['symbol']} {sig['direction']}: {why}")
                continue
            if p_sent >= P["pump_max_per_cycle"]:
                continue
            payload = {"kind": "early_signal", **{k2: sig[k2] for k2 in (
                "symbol", "direction", "price", "price_change_15m_pct", "price_change_1h_pct", "reasons", "invalidation")},
                "exchange": ex.name,
                "note": "Ankstyvas signalas: judesys tik prasideda (susispaudimas / proveržis arba kritimas po pakilimo). Ne investicinis patarimas."}
            if emit(payload, dry):
                p_sent += 1
                state.setdefault("alerts", {})[f"{sig['symbol']}|{sig['direction']}"] = {"time": t0, "level": sig["level"], "price": sig["price"]}
                state["day_count"] = state.get("day_count", 0) + 1
                if now_dt.hour < P["pump_early_until_h"]:
                    state["pump_early_count"] = state.get("pump_early_count", 0) + 1
    report["errors"] += errors
    report["checked"]["early"] = len(uni)
    report["checked"]["early_detail"] = checked + p_checked
    log(f"early exchange={ex.name} universe={len(uni)} shortlist={len(short)} checked={checked} signals={len(results)} sent={len(sent)} "
        f"pump_gate={p_total} pump_checked={p_checked} pump_signals={len(p_found)} pump_sent={p_sent} errors={len(errors)} time={time.time() - t0:.1f}s"
        + (f" errs={errors[:3]}" if errors else ""))


# ---------------------------------------------------------------- watchlist (RIVER etc.)
def run_watch(ex, state, dry):
    wl = load_json(WATCHLIST, {"coins": []})
    ws = state.setdefault("watch", {})
    tick = {t["symbol"]: t for t in (getattr(ex, "_tickers_cache", None) or ex.tickers())}
    n = 0
    for c in wl.get("coins", []):
        if not c.get("enabled", True):
            continue
        sym = c["symbol"]
        s = ws.setdefault(sym, {})
        if s.get("done"):
            continue
        exp = c.get("expires_at")
        if exp:
            try:
                if dt.datetime.now(dt.timezone.utc) > dt.datetime.fromisoformat(exp.replace("Z", "+00:00")):
                    continue
            except Exception:
                pass
        n += 1
        try:
            price = _f((tick.get(sym) or {}).get("lastPrice"))
            k15 = closed_and_open(ex.klines(sym, 15, 30))
            k5 = ex.klines(sym, 5, 12)
            if price is None or len(k15) < 6 or len(k5) < 4:
                raise RuntimeError("no data")
        except Exception as e:
            report["errors"].append(f"watch {sym}: {type(e).__name__}")
            log(f"watch {sym}: error {type(e).__name__}")
            continue
        pb_lo, pb_hi = c["pullback_low"], c["pullback_high"]
        recent_low = min(r[3] for r in k5[-4:])
        if pb_lo <= recent_low <= pb_hi:
            s["touched_pullback"] = True
            s["pullback_low"] = min(s.get("pullback_low", 1e18), recent_low)
        prev15_close = k15[-2][4] if k15[-1][0] + 900000 > time.time() * 1000 else k15[-1][4]
        closed15 = [r for r in k15 if r[0] + 900000 <= time.time() * 1000]
        prev15_close = closed15[-1][4]
        prev15_vol = closed15[-1][5]
        avg15_vol = sum(r[5] for r in closed15[-11:-1]) / max(1, len(closed15[-11:-1]))
        c15 = (price / k15[-2][1] - 1) * 100
        c1h = (price / k15[-5][1] - 1) * 100
        inv = c["invalidation"]
        signal = None
        if price <= inv:
            signal = ("NEGALIOJA (LONG atšauktas)", [f"Kaina nukrito žemiau {inv} palaikymo – {sym} LONG laukimas nebegalioja."], inv, True)
        elif s.get("touched_pullback") and price >= s["pullback_low"] * 1.005 and c["bounce_min"] <= price <= c["bounce_max"]:
            signal = ("LONG (atšokimas nuo palaikymo)",
                      [f"Kaina nusileido iki {s['pullback_low']:.4f} ({pb_lo}–{pb_hi} zonos) ir atšoko aukštyn.",
                       "Geresnis įėjimo taškas nei viduryje diapazono."], inv, True)
        elif (prev15_close >= c["breakout_close_15m"] and price >= c["breakout_price"] and prev15_vol >= avg15_vol * 0.9) or price >= c["breakout_high"]:
            signal = ("LONG (proveržis aukštyn)",
                      [f"Kaina pramušė pasipriešinimą aukštyn (dabartinė {price:.4f}).",
                       f"Patvirtintas proveržis virš {c['breakout_close_15m']} / {c['breakout_high']} zonos."],
                      c.get("breakout_invalidation", pb_hi), True)
        log(f"watch {sym} price={price:.4f} low5m={recent_low:.4f} prev15={prev15_close:.4f} touched={s.get('touched_pullback', False)} sig={bool(signal)}")
        if signal:
            direction, reasons, inval, done = signal
            payload = {"kind": "early_signal", "symbol": sym, "direction": direction, "price": round(price, 4),
                       "price_change_15m_pct": round(c15, 2), "price_change_1h_pct": round(c1h, 2),
                       "reasons": reasons, "invalidation": inval, "exchange": ex.name,
                       "note": f"{sym} stebėjimo pranešimas. Ne investicinis patarimas."}
            if emit(payload, dry) and done:
                s["done"] = True
                s["done_at"] = time.time()
    report["checked"]["watch"] = n


def closed_and_open(k):
    return k


# ---------------------------------------------------------------- solana radar
def parse_iso(s):
    if not s:
        return None
    try:
        s = s.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if "." in s:
            head, rest = s.split(".", 1)
            frac, i = "", 0
            while i < len(rest) and rest[i].isdigit():
                frac += rest[i]; i += 1
            s = head + "." + frac[:6] + rest[i:]
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def rugcheck(mint):
    for attempt in range(3):
        try:
            return market.get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=20)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(8 * (attempt + 1))
                continue
            return None
        except Exception:
            time.sleep(2)
    return None


def rc_eval(rc, pool_created, min_holders, max_age_min):
    holders = rc.get("totalHolders")
    holders = int(holders) if isinstance(holders, (int, float)) else 0
    created = parse_iso(rc.get("detectedAt")) or pool_created
    age = (time.time() - created) / 60 if created else None
    risks = rc.get("risks") or []
    dangers = [r.get("name") for r in risks if str(r.get("level", "")).lower() == "danger"]
    warns = [r.get("name") for r in risks if str(r.get("level", "")).lower() == "warn"]
    info = {"holders": holders, "age": age, "warns": warns, "price": rc.get("price"), "risks": risks}
    if holders < min_holders:
        return False, f"holders {holders} < {min_holders}", info
    if dangers:
        return False, "danger: " + ", ".join(map(str, dangers)), info
    if rc.get("graphInsidersDetected") or rc.get("insiderNetworks"):
        return False, "insiders", info
    if rc.get("rugged") is True:
        return False, "rugged", info
    if max_age_min is not None and (age is None or age > max_age_min):
        return False, f"token age {age}", info
    return True, "pass", info


def txc(tx):
    return {"buys": int(_f(tx.get("buys"), 0)), "sells": int(_f(tx.get("sells"), 0)),
            "buyers": int(_f(tx.get("buyers"), 0)), "sellers": int(_f(tx.get("sellers"), 0))}


def ratio_ok(c, mn):
    if c is None:
        return False
    return c["buys"] >= mn * c["sells"] and c["buyers"] > c["sellers"]


def run_solana(state, dry):
    P = SOL
    t0 = time.time()
    if not in_hours(P["start_h"], P["end_h"]):
        log("solana: outside window")
        report["checked"]["solana"] = 0
        return
    seen = state.setdefault("sol_seen", {})
    now = time.time()
    for k in [k for k, t in seen.items() if now - t > 86400]:
        del seen[k]
    pools, fetched = {}, 0
    for i, pg in enumerate(P["pages"]):
        if i:
            time.sleep(2.0)
        try:
            d = market.get_json(f"https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page={pg}&include=base_token")
            fetched += 1
        except Exception as e:
            report["errors"].append(f"GT page {pg}: {type(e).__name__} {getattr(e, 'code', '')}")
            if getattr(e, "code", None) == 429:
                time.sleep(20)
            continue
        syms = {t.get("id"): (t.get("attributes") or {}).get("symbol") for t in d.get("included") or []}
        for p in d.get("data") or []:
            a = p.get("attributes") or {}
            bid = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or ""
            mint = bid.split("_", 1)[1] if "_" in bid else bid
            created = parse_iso(a.get("pool_created_at"))
            if not mint or created is None:
                continue
            cur = pools.get(mint)
            if cur is None or created < cur["created"]:
                tx = (a.get("transactions") or {}).get("m5") or {}
                pools[mint] = {"created": created, "reserve": _f(a.get("reserve_in_usd"), 0), "buyers": int(_f(tx.get("buyers"), 0)),
                               "price": a.get("base_token_price_usd"), "pool": a.get("address"),
                               "symbol": syms.get(bid) or (a.get("name") or "").split(" / ")[0], "tx": txc(tx)}
    now = time.time()
    cands = []
    for mint, v in pools.items():
        age = (now - v["created"]) / 60
        if P["age_min"] <= age <= P["age_max"] and v["reserve"] >= P["min_reserve"] and v["buyers"] >= P["min_buyers"] and mint not in seen:
            cands.append((mint, v, age))
    alerts = [t for t in state.get("sol_alerts", []) if now - t < 3600]
    passes = sent = rc_n = 0
    for mint, v, age in cands:
        if rc_n >= P["rc_max_per_run"]:
            break
        seen[mint] = time.time()
        rc_n += 1
        rc = rugcheck(mint)
        if rc is None:
            log(f"solana cand {v['symbol']}: rugcheck unavailable")
            continue
        ok, reason, info = rc_eval(rc, v["created"], P["min_holders"], P["max_token_age_min"])
        log(f"solana cand {v['symbol']} {mint} pool_age={age:.1f} liq={v['reserve']:.0f} buyers={v['buyers']} holders={info['holders']} -> {'PASS' if ok else 'reject'} ({reason})")
        if not ok:
            continue
        passes += 1
        if not ratio_ok(v["tx"], P["min_buy_sell_ratio"]):
            continue
        fresh = None
        try:
            fa = (market.get_json(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{v['pool']}", timeout=8).get("data") or {}).get("attributes") or {}
            fresh = txc((fa.get("transactions") or {}).get("m5") or {})
        except Exception:
            pass
        if not ratio_ok(fresh, P["min_buy_sell_ratio"]):
            log(f"solana cand {v['symbol']}: reject buy/sell recheck")
            continue
        links = {"twitter_url": None, "telegram_url": None, "website_url": None}
        try:
            dx = market.get_json(f"https://api.dexscreener.com/latest/dex/tokens/{mint}", timeout=8)
            for p in dx.get("pairs") or []:
                inf = p.get("info") or {}
                for so in inf.get("socials") or []:
                    t = str(so.get("type", "")).lower()
                    if t in ("twitter", "x") and not links["twitter_url"]:
                        links["twitter_url"] = so.get("url")
                    if t in ("telegram", "tg") and not links["telegram_url"]:
                        links["telegram_url"] = so.get("url")
                for w in inf.get("websites") or []:
                    links["website_url"] = links["website_url"] or w.get("url")
        except Exception:
            pass
        r = fresh["buys"] / fresh["sells"] if fresh["sells"] else 999.0
        payload = {"kind": "solana_radar", "symbol": v["symbol"], "mint": mint,
                   "name": (rc.get("tokenMeta") or {}).get("name"),
                   "age_min": round(info["age"], 1), "holders": info["holders"],
                   "price_usd": _f(info["price"]) or _f(v["price"]), "liquidity_usd": round(v["reserve"], 2),
                   "risks": info["warns"], "pool_url": f"https://www.geckoterminal.com/solana/pools/{v['pool']}",
                   "source": "geckoterminal", **links,
                   "buys_5m": fresh["buys"], "sells_5m": fresh["sells"], "buyers_5m": fresh["buyers"], "sellers_5m": fresh["sellers"],
                   "buy_sell_ratio": round(r, 2),
                   "note": "Solana radaras: RugCheck be pavojingų rizikų. Ne investicinis patarimas."}
        if len(alerts) >= P["max_alerts_per_hour"]:
            log(f"solana alert cap reached, dropped {v['symbol']}")
            continue
        if emit(payload, dry):
            alerts.append(time.time())
            sent += 1
    state["sol_alerts"] = alerts
    report["checked"]["solana"] = len(pools)
    log(f"solana pages={fetched}/{len(P['pages'])} pools={len(pools)} prefiltered={len(cands)} rugcheck={rc_n} passes={passes} sent={sent} time={time.time() - t0:.1f}s")


# ---------------------------------------------------------------- runners radar (2-3 months old)
MAJORS = {"WETH", "ETH", "WBNB", "BNB", "WBTC", "BTC", "CBBTC", "SOL", "WSOL", "USDC", "USDT", "DAI", "USDE", "FDUSD",
          "STETH", "WSTETH", "WEETH", "CBETH", "RETH", "JITOSOL", "MSOL", "USD1", "PYUSD", "USDS", "EURC", "BUSD",
          "LINK", "UNI", "AAVE", "JUP", "RAY", "JTO", "PYTH", "BONK", "WIF", "PEPE", "TRUMP", "CAKE", "XRP", "DOGE",
          "MORPHO", "ENA", "ETHFI", "PENDLE", "VIRTUAL", "AERO", "USDG", "USDC.E", "USDT0", "WETH.E", "BTCB", "ETHB"}
GOPLUS_CHAIN = {"eth": "1", "bsc": "56", "base": "8453"}


def tokenized_stock(sym, addr):
    """Tokenized shares (Coinbase 'xxxc' on Base, Ondo/Backed 'xxxon') are not memecoin runners."""
    if addr.lower().startswith("0xb200"):
        return True
    s = sym.strip()
    return bool(re.search(r"(on|x)$", s) and re.search(r"[A-Z]", s[:-2] or s) and s[:-2].isupper()) or bool(re.search(r"c$", s) and s[:-1].isupper() and len(s) >= 3)


def dex_info(addrs):
    out = {}
    for i in range(0, len(addrs), 30):
        chunk = addrs[i:i + 30]
        try:
            d = market.get_json("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk), timeout=15)
        except Exception:
            continue
        for p in d.get("pairs") or []:
            a = ((p.get("baseToken") or {}).get("address") or "")
            key = a.lower()
            inf = p.get("info") or {}
            socials = [s for s in (inf.get("socials") or [])]
            cur = out.setdefault(key, {"socials": [], "websites": [], "created": None, "symbol": (p.get("baseToken") or {}).get("symbol")})
            cur["socials"] += socials
            cur["websites"] += inf.get("websites") or []
            pc = p.get("pairCreatedAt")
            if pc and (cur["created"] is None or pc < cur["created"]):
                cur["created"] = pc
        time.sleep(0.3)
    return out


def goplus(chain, addr):
    try:
        d = market.get_json(f"https://api.gopluslabs.io/api/v1/token_security/{GOPLUS_CHAIN[chain]}?contract_addresses={addr}", timeout=15)
        return (d.get("result") or {}).get(addr.lower())
    except Exception:
        return None


def run_runners(state, dry, force=False):
    P = RUN
    t0 = time.time()
    last = state.get("runners_last", 0)
    if not force and time.time() - last < P["every_h"] * 3600:
        log(f"runners: skipped, last run {int((time.time() - last) / 60)} min ago (every {P['every_h']} h)")
        report["checked"]["runners"] = "skipped"
        return
    pools_seen, scanned = {}, 0
    for net in P["networks"]:
        for page in range(1, P["pages"] + 1):
            try:
                d = market.get_json(f"https://api.geckoterminal.com/api/v2/networks/{net}/pools?page={page}&sort=h24_volume_usd_desc")
            except Exception as e:
                report["errors"].append(f"runners GT {net} p{page}: {type(e).__name__} {getattr(e, 'code', '')}")
                time.sleep(6)
                continue
            scanned += 1
            for p in d.get("data") or []:
                a = p.get("attributes") or {}
                created = parse_iso(a.get("pool_created_at"))
                if created is None:
                    continue
                age = (time.time() - created) / 86400
                if not (P["age_min_d"] <= age <= P["age_max_d"]):
                    continue
                bid = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or ""
                addr = bid.split("_", 1)[1] if "_" in bid else bid
                name = a.get("name") or ""
                sym = name.split(" / ")[0].strip()
                quote = name.split(" / ")[1].split(" ")[0].strip() if " / " in name else ""
                if not addr or sym.upper() in MAJORS or sym.upper() in STABLES or tokenized_stock(sym, addr):
                    continue
                liq = _f(a.get("reserve_in_usd"), 0) or 0
                vol = _f((a.get("volume_usd") or {}).get("h24"), 0) or 0
                ch = _f((a.get("price_change_percentage") or {}).get("h24"), 0) or 0
                fdv = _f(a.get("market_cap_usd")) or _f(a.get("fdv_usd"))
                if liq < P["min_liquidity"] or vol < P["min_volume_24h"]:
                    continue
                if not (P["min_h24_change"] <= ch <= P["max_h24_change"]):
                    continue
                if fdv and fdv > P["max_fdv"]:
                    continue
                key = f"{net}:{addr.lower()}"
                if key not in pools_seen or liq > pools_seen[key]["liq"]:
                    pools_seen[key] = {"net": net, "addr": addr, "symbol": sym, "age": age, "liq": liq, "vol": vol,
                                       "ch24": ch, "fdv": fdv, "pool": a.get("address"), "quote": quote}
            time.sleep(2.1)
    cands = list(pools_seen.values())
    dx = dex_info([c["addr"] for c in cands]) if cands else {}
    sent_map = state.setdefault("runners_sent", {})
    for k in [k for k, t in sent_map.items() if time.time() - t > 30 * 86400]:
        del sent_map[k]
    passed = []
    for c in cands:
        key = f"{c['net']}:{c['addr'].lower()}"
        if key in sent_map and time.time() - sent_map[key] < P["cooldown_d"] * 86400:
            continue
        info = dx.get(c["addr"].lower()) or {}
        socials = info.get("socials") or []
        types = {str(s.get("type", "")).lower() for s in socials}
        has_social = bool(types & {"twitter", "x", "telegram", "tg"}) or bool(info.get("websites"))
        # token age: earliest DexScreener pair, if known, must also be in the 2-3 month band (pool can be newer than token)
        if info.get("created"):
            tage = (time.time() * 1000 - info["created"]) / 86400000
            if tage > P["age_max_d"] + 15:
                log(f"runners {c['symbol']} {c['net']}: reject token age {tage:.0f} d")
                continue
        if not has_social:
            log(f"runners {c['symbol']} {c['net']}: reject no social links")
            continue
        holders, risks = None, []
        if c["net"] == "solana":
            rc = rugcheck(c["addr"])
            if rc is None:
                log(f"runners {c['symbol']}: rugcheck unavailable")
                continue
            holders = int(rc.get("totalHolders") or 0)
            dangers = [r.get("name") for r in (rc.get("risks") or []) if str(r.get("level", "")).lower() == "danger"]
            if dangers or rc.get("rugged") is True:
                risks += dangers or ["rugged"]
        else:
            gp = goplus(c["net"], c["addr"])
            if gp is None:
                log(f"runners {c['symbol']} {c['net']}: goplus unavailable")
                continue
            holders = int(_f(gp.get("holder_count"), 0) or 0)
            for flag in ("is_honeypot", "cannot_sell_all", "hidden_owner", "owner_change_balance", "is_blacklisted"):
                if str(gp.get(flag, "0")) == "1":
                    risks.append(flag)
            if (_f(gp.get("sell_tax"), 0) or 0) > 0.10 or (_f(gp.get("buy_tax"), 0) or 0) > 0.10:
                risks.append("tax>10%")
            try:
                hp = market.get_json(f"https://api.honeypot.is/v2/IsHoneypot?address={c['addr']}&chainID={GOPLUS_CHAIN[c['net']]}", timeout=12)
                if ((hp.get("honeypotResult") or {}).get("isHoneypot")) is True:
                    risks.append("honeypot.is")
            except Exception:
                pass
        if holders is None or holders < P["min_holders"]:
            log(f"runners {c['symbol']} {c['net']}: reject holders {holders}")
            continue
        if risks:
            log(f"runners {c['symbol']} {c['net']}: reject risks {risks}")
            continue
        c.update({"holders": holders, "socials": sorted(types), "websites": [w.get("url") for w in info.get("websites") or []][:2],
                  "social_urls": [s.get("url") for s in socials][:3]})
        passed.append(c)
        log(f"runners CANDIDATE {c['symbol']} {c['net']} age={c['age']:.0f}d holders={holders} liq={c['liq']:.0f} vol24={c['vol']:.0f} ch24={c['ch24']}")
    passed.sort(key=lambda c: -c["vol"])
    sent = 0
    for c in passed[:P["max_alerts"]]:
        payload = {"kind": "runners_radar", "symbol": c["symbol"], "network": c["net"], "contract": c["addr"],
                   "age_days": round(c["age"]), "holders": c["holders"], "liquidity_usd": round(c["liq"]),
                   "volume_24h_usd": round(c["vol"]), "price_change_24h_pct": c["ch24"],
                   "market_cap_usd": round(c["fdv"]) if c["fdv"] else None,
                   "socials": c["social_urls"], "websites": c["websites"],
                   "pool_url": f"https://www.geckoterminal.com/{c['net']}/pools/{c['pool']}",
                   "note": "Runnerių radaras: 2–3 mėn. moneta, ≥50 piniginių, kritinių rizikų nerasta, yra bendruomenės nuorodos. Prieš pirkimą patikrinti X/Reddit/Telegram aktyvumą. Ne investicinis patarimas."}
        if emit(payload, dry):
            sent += 1
            sent_map[f"{c['net']}:{c['addr'].lower()}"] = time.time()
    state["runners_last"] = time.time()
    report["checked"]["runners"] = len(cands)
    report["checked"]["runners_pages"] = scanned
    log(f"runners pages={scanned} aged_candidates={len(cands)} passed={len(passed)} sent={sent} time={time.time() - t0:.1f}s")


def main():
    t0 = time.time()
    only = None
    if "--only" in sys.argv:
        only = set(sys.argv[sys.argv.index("--only") + 1].split(","))
    pref = os.environ.get("EXCHANGE", "auto")
    if "--exchange" in sys.argv:
        pref = sys.argv[sys.argv.index("--exchange") + 1]
    state = load_json(STATE, {})
    if not isinstance(state, dict):
        state = {}
    ex = None
    if only is None or only & {"early", "watch"}:
        try:
            ex, errs = market.select(pref, log)
            log(f"exchange: {ex.name}")
            report["exchange"] = ex.name
        except Exception as e:
            report["errors"].append(str(e))
            log(f"exchange selection failed: {e}")
    for name, fn in (("early", lambda: run_early(ex, state.setdefault("early", {}), DRY)),
                     ("watch", lambda: run_watch(ex, state, DRY)),
                     ("solana", lambda: run_solana(state, DRY)),
                     ("runners", lambda: run_runners(state, DRY, force=DRY or "--runners" in sys.argv))):
        if only is not None and name not in only:
            continue
        if name in ("early", "watch") and ex is None:
            continue
        try:
            fn()
        except Exception as e:
            report["errors"].append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
            log(f"{name} error {type(e).__name__}: {str(e)[:160]}")
    if not DRY:
        state["last_run"] = time.time()
        save_json(STATE, state)
    summary = {"dry_run": DRY, "exchange": report.get("exchange"), "checked": report["checked"],
               "would_send": report["would_send"], "sent": report["sent"], "errors": report["errors"],
               "http_requests": market.requests_made, "runtime_s": round(time.time() - t0, 1)}
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    # fail the job only if nothing could be checked at all
    if ex is None and (only is None or only & {"early", "watch"}) and not report["checked"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
