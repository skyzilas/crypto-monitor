#!/usr/bin/env python3
"""Public futures market data with automatic exchange fallback.

Order: Bybit -> Gate.io -> OKX.
Bybit returns HTTP 403 to United States IP addresses (Bybit API docs: "You are using U.S IP").
GitHub-hosted runners are usually in the US, so the cloud job falls back to Gate.io,
which lists the same style of USDT perpetuals (including BAN, BEAT, RIVER) and is not
known to geo-block public market data. OKX is the second fallback (it does not list BAN).

All methods return Bybit-shaped data so the detectors stay unchanged:
  tickers(): list of dicts with symbol, lastPrice, turnover24h, highPrice24h, lowPrice24h,
             prevPrice1h (may be None), price24hPcnt, bid1Price, ask1Price, openInterest, fundingRate
  instruments(): {symbol: kind} where kind is "" for crypto
  klines5(symbol, limit): oldest-first [(ts_ms, o, h, l, c, vol, turnover_quote)]
  oi15(symbol): {ts_ms: open_interest}
  account_ratio(symbol): long-account share 0..1 or None
  klines(symbol, interval_min, limit)
"""
import json, time, urllib.request, urllib.error

UA = {"User-Agent": "Mozilla/5.0 (cloud-monitor)", "Accept": "application/json"}
requests_made = 0


def _f(x, default=None):
    try:
        return float(x)
    except Exception:
        return default


def get_json(url, timeout=15, tries=3):
    global requests_made
    last = None
    for attempt in range(tries):
        requests_made += 1
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (403, 451):
                raise
            if e.code == 429 or e.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET failed: {type(last).__name__}")


class Bybit:
    name = "Bybit"
    base = "https://api.bybit.com"

    def _get(self, path):
        d = get_json(self.base + path)
        if d.get("retCode") != 0:
            raise RuntimeError(str(d.get("retMsg")))
        return d["result"]

    def tickers(self):
        return self._get("/v5/market/tickers?category=linear")["list"]

    def instruments(self):
        out, cursor = {}, ""
        for _ in range(3):
            res = self._get("/v5/market/instruments-info?category=linear&limit=1000" + (f"&cursor={cursor}" if cursor else ""))
            for x in res["list"]:
                if x.get("contractType") == "LinearPerpetual":
                    out[x["symbol"]] = x.get("symbolType", "")
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        return out

    def klines(self, sym, interval_min, limit):
        rows = self._get(f"/v5/market/kline?category=linear&symbol={sym}&interval={interval_min}&limit={limit}")["list"]
        rows = [(int(r[0]), _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5]), _f(r[6])) for r in rows]
        rows.reverse()
        return rows

    def klines5(self, sym, limit=400):
        return self.klines(sym, 5, limit)

    def oi15(self, sym, limit=12):
        rows = self._get(f"/v5/market/open-interest?category=linear&symbol={sym}&intervalTime=15min&limit={limit}")["list"]
        return {int(r["timestamp"]): _f(r["openInterest"]) for r in rows}

    def account_ratio(self, sym):
        rows = self._get(f"/v5/market/account-ratio?category=linear&symbol={sym}&period=15min&limit=1")["list"]
        return _f(rows[0]["buyRatio"]) if rows else None


class Gate:
    name = "Gate"
    base = "https://api.gateio.ws/api/v4"

    @staticmethod
    def _c(sym):
        return sym[:-4] + "_USDT" if sym.endswith("USDT") else sym

    @staticmethod
    def _s(contract):
        return contract.replace("_", "")

    def tickers(self):
        out = []
        for t in get_json(self.base + "/futures/usdt/tickers"):
            c = t.get("contract", "")
            if not c.endswith("_USDT"):
                continue
            out.append({
                "symbol": self._s(c),
                "lastPrice": t.get("last"),
                "turnover24h": t.get("volume_24h_quote") or t.get("volume_24h_settle"),
                "highPrice24h": t.get("high_24h"),
                "lowPrice24h": t.get("low_24h"),
                "prevPrice1h": None,
                "price24hPcnt": (_f(t.get("change_percentage"), 0) or 0) / 100,
                "bid1Price": t.get("highest_bid"),
                "ask1Price": t.get("lowest_ask"),
                "openInterest": t.get("total_size"),
                "fundingRate": t.get("funding_rate"),
            })
        return out

    def instruments(self):
        out = {}
        for x in get_json(self.base + "/futures/usdt/contracts"):
            if x.get("status") != "trading" or x.get("in_delisting"):
                continue
            kind = x.get("contract_type") or ""
            if x.get("is_pre_market"):
                kind = kind or "premarket"
            out[self._s(x["name"])] = kind
        return out

    def klines(self, sym, interval_min, limit):
        iv = {5: "5m", 15: "15m", 60: "1h"}[interval_min]
        rows = get_json(self.base + f"/futures/usdt/candlesticks?contract={self._c(sym)}&interval={iv}&limit={min(limit, 1999)}")
        out = [(int(r["t"]) * 1000, _f(r["o"]), _f(r["h"]), _f(r["l"]), _f(r["c"]), _f(r.get("v")), _f(r.get("sum"), 0)) for r in rows]
        out.sort(key=lambda r: r[0])
        return out

    def klines5(self, sym, limit=400):
        return self.klines(sym, 5, limit)

    def oi15(self, sym, limit=12):
        rows = get_json(self.base + f"/futures/usdt/contract_stats?contract={self._c(sym)}&interval=15m&limit={limit}")
        return {int(r["time"]) * 1000: _f(r.get("open_interest")) for r in rows}

    def account_ratio(self, sym):
        rows = get_json(self.base + f"/futures/usdt/contract_stats?contract={self._c(sym)}&interval=15m&limit=1")
        if not rows:
            return None
        lu, su = _f(rows[-1].get("long_users")), _f(rows[-1].get("short_users"))
        if lu is None or su is None or lu + su == 0:
            return None
        return lu / (lu + su)


class Okx:
    name = "OKX"
    base = "https://www.okx.com"

    @staticmethod
    def _i(sym):
        return sym[:-4] + "-USDT-SWAP"

    @staticmethod
    def _s(inst):
        return inst.replace("-USDT-SWAP", "USDT")

    def __init__(self):
        self.ctval = {}
        self.kind = {}

    def _load(self):
        if self.ctval:
            return
        for x in get_json(self.base + "/api/v5/public/instruments?instType=SWAP")["data"]:
            if x["instId"].endswith("-USDT-SWAP") and x.get("ctType") == "linear":
                s = self._s(x["instId"])
                self.ctval[s] = _f(x.get("ctVal"), 1) or 1
                self.kind[s] = "" if x.get("instCategory") == "1" and x.get("state") == "live" else "noncrypto"

    def instruments(self):
        self._load()
        return dict(self.kind)

    def tickers(self):
        self._load()
        out = []
        for t in get_json(self.base + "/api/v5/market/tickers?instType=SWAP")["data"]:
            iid = t["instId"]
            if not iid.endswith("-USDT-SWAP"):
                continue
            s = self._s(iid)
            last = _f(t.get("last"))
            op = _f(t.get("open24h"))
            out.append({
                "symbol": s,
                "lastPrice": t.get("last"),
                "turnover24h": (_f(t.get("volCcy24h"), 0) or 0) * (last or 0),
                "highPrice24h": t.get("high24h"),
                "lowPrice24h": t.get("low24h"),
                "prevPrice1h": None,
                "price24hPcnt": (last / op - 1) if last and op else 0,
                "bid1Price": t.get("bidPx"),
                "ask1Price": t.get("askPx"),
                "openInterest": None,
                "fundingRate": None,
            })
        return out

    def _candles(self, sym, bar, limit):
        rows, after = [], ""
        while len(rows) < limit:
            n = min(100, limit - len(rows))
            url = self.base + f"/api/v5/market/history-candles?instId={self._i(sym)}&bar={bar}&limit={n}" + (f"&after={after}" if after else "")
            data = get_json(url)["data"]
            if not data:
                break
            rows += data
            after = data[-1][0]
            if len(data) < n:
                break
        cv = self.ctval.get(sym, 1)
        out = [(int(r[0]), _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[6]), _f(r[7], 0)) for r in rows]
        out.sort(key=lambda r: r[0])
        return out[-limit:]

    def klines(self, sym, interval_min, limit):
        self._load()
        return self._candles(sym, {5: "5m", 15: "15m", 60: "1H"}[interval_min], limit)

    def klines5(self, sym, limit=400):
        return self.klines(sym, 5, limit)

    def oi15(self, sym, limit=12):
        rows = get_json(self.base + f"/api/v5/rubik/stat/contracts/open-interest-history?instId={self._i(sym)}&period=15m&limit={limit}")["data"]
        return {int(r[0]): _f(r[2]) for r in rows}

    def account_ratio(self, sym):
        rows = get_json(self.base + f"/api/v5/rubik/stat/contracts/long-short-account-ratio-contract?instId={self._i(sym)}&period=5m&limit=1")["data"]
        if not rows:
            return None
        r = _f(rows[0][1])
        return r / (1 + r) if r is not None else None

    def funding(self, sym):
        d = get_json(self.base + f"/api/v5/public/funding-rate?instId={self._i(sym)}")["data"]
        return _f(d[0].get("fundingRate")) if d else None


def select(preferred="auto", log=print):
    """Return the first exchange that answers. preferred: auto|bybit|gate|okx."""
    order = {"bybit": [Bybit], "gate": [Gate], "okx": [Okx]}.get(preferred, [Bybit, Gate, Okx])
    errors = []
    for cls in order:
        ex = cls()
        try:
            t = ex.tickers()
            if t:
                ex._tickers_cache = t
                return ex, errors
            errors.append(f"{ex.name}: empty tickers")
        except Exception as e:
            code = getattr(e, "code", "")
            errors.append(f"{ex.name}: {type(e).__name__} {code}".strip())
            log(f"exchange {ex.name} unavailable ({type(e).__name__} {code}); trying next")
    raise RuntimeError("no exchange reachable: " + "; ".join(errors))
