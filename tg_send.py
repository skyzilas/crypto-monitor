#!/usr/bin/env python3
"""Direct Telegram delivery for cloud crypto alerts. Standard library only."""
import html
import os
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal

TOKEN_PATH = "TELEGRAM_BOT_TOKEN"
CHAT_PATH = "TELEGRAM_CHAT_ID"
DISCLAIMER = "Ne investicinis patarimas."
RADAR_DISCLAIMER = "Labai nauja, labai rizikinga moneta, ne patarimas pirkti; max 5–10 € ir parduok bent pusę ties +20–30 %."


class Html(str):
    """Already escaped Telegram HTML, built only from safe helpers below."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _log(message):
    try:
        print(time.strftime("%Y-%m-%d %H:%M:%S") + " [telegram] " + message,
              file=sys.stderr, flush=True)
    except Exception:
        pass


def _esc(value):
    return html.escape(str(value), quote=False)


def _addr_line(line):
    s = line.strip()
    return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44}", s))


def to_html(text):
    if isinstance(text, Html):
        return str(text)
    text = str(text)
    tick = chr(96)
    pattern = re.compile(
        tick * 3 + r"[^\n" + tick + r"]*\n?(.*?)" + tick * 3
        + r"|" + tick + r"([^" + tick + r"\n]+)" + tick,
        re.S,
    )

    def plain(s):
        return "\n".join(
            "<code>" + _esc(line.strip()) + "</code>" if _addr_line(line) else _esc(line)
            for line in s.split("\n")
        )

    out = []
    pos = 0
    for m in pattern.finditer(text):
        out.append(plain(text[pos:m.start()]))
        if m.group(1) is not None:
            content = m.group(1).strip("\n")
            tag = "pre" if "\n" in content else "code"
        else:
            content = m.group(2)
            tag = "code"
        out.append("<" + tag + ">" + _esc(content) + "</" + tag + ">")
        pos = m.end()
    out.append(plain(text[pos:]))
    return "".join(out)


def _length(s):
    return len(s.encode("utf-16-le")) // 2


def _chunks(text):
    rendered = to_html(text)
    if _length(rendered) <= 4000:
        return [rendered]
    if not isinstance(text, Html):
        return _split_plain(str(text))

    def plain_html(s):
        return _esc(html.unescape(s))

    # Messages generated here have one complete HTML block per line.
    chunks = []
    current = ""
    for line in str(text).split("\n"):
        parts = [line]
        if _length(line) > 1500:
            if line.startswith("<pre>") and line.endswith("</pre>"):
                parts = [line]
            else:
                value = html.unescape(re.sub(r"</?(?:code|pre)>", "", line))
                parts = [plain_html(value[i:i + 250]) for i in range(0, len(value), 250)]
        for part in parts:
            if current and _length(current + "\n" + part) > 1500:
                chunks.append(current)
                current = ""
            current = current + "\n" + part if current else part
    if current:
        chunks.append(current)
    return [c for c in chunks if c.strip()]


def _split_plain(text):
    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        while _length(line) > 250:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:250])
            line = line[250:]
        if current and _length(current + line) > 250:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return [to_html(c) for c in chunks if c.strip()]


def _read(name):
    return os.environ.get(name, "").strip()


def _telegram(text):
    token = _read(TOKEN_PATH)
    chat = _read(CHAT_PATH)
    if not token or not chat:
        return False
    try:
        chunks = _chunks(text)
    except Exception as e:
        _log("formatting error " + type(e).__name__)
        return False
    if not chunks:
        return False
    opener = urllib.request.build_opener(_NoRedirect)
    for chunk in chunks:
        data = json.dumps({
            "chat_id": chat,
            "text": chunk,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }, ensure_ascii=False).encode("utf-8")
        ok = False
        for attempt in range(3):
            delay = 1 + attempt
            try:
                req = urllib.request.Request(
                    "https://api.telegram.org/bot" + token + "/sendMessage",
                    data=data,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=8) as r:
                    result = json.loads(r.read().decode("utf-8"))
                if result.get("ok") is True:
                    ok = True
                    break
                _log("send failed, attempt " + str(attempt + 1))
            except urllib.error.HTTPError as e:
                _log("send failed HTTP " + str(e.code) + ", attempt " + str(attempt + 1))
                if e.code == 429:
                    try:
                        retry = float(json.loads(e.read().decode("utf-8")).get("parameters", {}).get("retry_after", delay))
                        delay = min(max(retry, delay), 5)
                    except Exception:
                        pass
            except Exception as e:
                # Exception text may contain the request URL and token; log only its type.
                _log("send failed " + type(e).__name__ + ", attempt " + str(attempt + 1))
            if attempt < 2:
                time.sleep(delay)
        if not ok:
            return False
    return True


def send(text, fallback=None):
    """Send to Telegram; on failure call fallback() once, if provided."""
    try:
        if _telegram(text):
            return True
    except Exception as e:
        _log("send error " + type(e).__name__)
    if fallback is not None:
        try:
            return bool(fallback())
        except Exception as e:
            _log("fallback error " + type(e).__name__)
    return False


def deliver(build, fallback, log=None):
    """Build a Telegram message lazily; preserve the caller's original webhook fallback."""
    try:
        if send(build()):
            if log:
                try:
                    log("Telegram alert sent")
                except Exception:
                    pass
            return True
    except Exception as e:
        _log("delivery error " + type(e).__name__)
    if log:
        try:
            log("Telegram unavailable; using webhook fallback")
        except Exception:
            pass
    return bool(fallback())


def _num(value):
    if value is None or value == "":
        return None
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _dec(value, digits=1):
    x = _num(value)
    if x is None:
        return "nėra duomenų"
    return f"{x:.{digits}f}".replace(".", ",")


def _price(value):
    if value is None or value == "":
        return "nėra duomenų"
    x = _num(value)
    if x is None:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"\d+(\.\d+)?", value):
        return value
    try:
        s = format(Decimal(str(value)), "f")
    except Exception:
        return str(value)
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _usd(value):
    x = _num(value)
    if x is None:
        return "nėra duomenų"
    return "$" + f"{x:,.0f}".replace(",", " ")


def _move(value, period):
    x = _num(value)
    if x is None:
        return None
    if x > 0:
        return f"🟢 Per {period} kaina pakilo {_dec(x, 2)} %."
    if x < 0:
        return f"🔴 Per {period} kaina nukrito {_dec(abs(x), 2)} %."
    return f"Per {period} kaina nepakito."


def _plain_reason(reason):
    r = str(reason).strip()
    n = r"([+-]?\d+(?:[.,]\d+)?)"

    m = re.fullmatch(r"1–3 min pagreitis " + n + r" % \(1 h " + n + r" %\)", r)
    if m:
        def f(s):
            return float(s.replace(",", "."))
        return " ".join(x for x in (_move(f(m.group(1)), "3 min."), _move(f(m.group(2)), "valandą")) if x)

    m = re.fullmatch(r"apyvartos šuolis ×" + n + r" per 3 min", r)
    if m:
        return f"Per 3 min. prekybos apyvarta {m.group(1)} karto didesnė nei įprastai."

    m = re.fullmatch(r"pramuštas (\d+) min (maksimumas|minimumas) (.+)", r)
    if m:
        if m.group(2) == "maksimumas":
            return f"Kaina viršijo {m.group(1)} min. aukščiausią tašką ({m.group(3)})."
        return f"Kaina nukrito žemiau {m.group(1)} min. žemiausio taško ({m.group(3)})."

    m = re.fullmatch(r"atviros pozicijos \+" + n + r" % per 30 min", r)
    if m:
        return f"Per 30 min. atvirų pozicijų padaugėjo 🟢 {m.group(1)} %."

    m = re.fullmatch(r"funding " + n + r" % \((short|long) perpildyti\)", r)
    if m:
        side = "SHORT" if m.group(2) == "short" else "LONG"
        return f"Finansavimo mokestis {m.group(1)} %, rinkoje daug {side} pozicijų."

    m = re.fullmatch(r"stipresnė už rinką " + n + r" % \(5 min\)", r)
    if m:
        value = abs(float(m.group(1).replace(",", ".")))
        if float(m.group(1).replace(",", ".")) >= 0:
            return f"Per 5 min. moneta šia kryptimi judėjo labiau nei likusi rinka (skirtumas {_dec(value)} proc. punkto)."
        return f"Per 5 min. moneta šia kryptimi judėjo mažiau nei likusi rinka (skirtumas {_dec(value)} proc. punkto)."

    m = re.fullmatch(r"5m RSI " + n, r)
    if m:
        x = float(m.group(1).replace(",", "."))
        suffix = ""
        if x >= 68:
            suffix = " (kaina jau gali būti per daug pakilusi)"
        elif x <= 33:
            suffix = " (kaina jau gali būti per daug nukritusi)"
        return f"5 min. RSI yra {m.group(1)}{suffix}."

    if r.startswith("balas "):
        return ""

    r = r.replace("Kitas tikslas ~1.68 (savaitinė MA28), struktūros atšaukimas žemiau 1.42.",
                  "Kitas tikslas – apie 1.68 (savaitinis 28 žvakių vidurkis).")
    r = r.replace(" (MA28 zona)", " (28 žvakių vidurkio zona)")
    r = r.replace("LONG struktūra lūžo – dominuoja pardavėjai; SHORT atšaukimas virš 1.43.",
                  "Kaina nebesilaiko ankstesnės atramos, dabar vyrauja pardavėjai.")
    r = r.replace("; SHORT atšaukimas virš 1.70.", ".")
    r = r.replace("; atšaukimas žemiau 1.385.", ".")
    r = r.replace("Kaina pramušė 1.385 palaikymą žemyn", "Kaina nukrito žemiau 1.385 atramos")
    r = r.replace("Kaina pramušė 24 val. piką", "Kaina viršijo 24 val. aukščiausią tašką")
    if r and r[-1] not in ".!?":
        r += "."
    return r[:1].upper() + r[1:]


def early_message(payload):
    kind = payload.get("kind")
    if kind != "early_signal":
        if payload.get("message"):
            return str(payload["message"])
        raise ValueError("unsupported payload")
    direction = str(payload.get("direction", ""))
    if "NEGALIOJA" in direction.upper() or "ATŠAUKT" in direction.upper():
        side = "🔴 LONG atšauktas"
    elif "LONG" in direction.upper():
        side = "🟢 LONG"
    elif "SHORT" in direction.upper():
        side = "🔴 SHORT"
    else:
        raise ValueError("unknown direction")
    reasons = payload.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    body = " ".join(x for x in (_plain_reason(r) for r in reasons) if x)
    body = " ".join(body.splitlines())
    if not body:
        body = "Kaina pradėjo judėti, išaugo prekybos apyvarta." if not payload.get("message") else " ".join(str(payload["message"]).splitlines())
    return "\n".join([
        f"⚡ Ankstyvas signalas: {side} {payload['symbol']} {_price(payload.get('price'))} ({payload.get('exchange') or 'Bybit'})",
        body,
        *([] if "NEGALIOJA" in direction.upper() or payload.get("invalidation") is None else [
            (f"Signalas negalioja, jei kaina pasieks {_price(payload.get('invalidation'))}.")
            for _ in (0,)
        ]),
        DISCLAIMER,
    ])


def _risk(value):
    if isinstance(value, dict):
        value = value.get("name") or value.get("description") or ""
    s = str(value or "").strip()
    low = s.lower()
    translations = [
        ("lp unlocked", "didelė dalis likvidumo neužrakinta"),
        ("low liquidity", "mažas likvidumas"),
        ("lp providers", "mažai likvidumo teikėjų"),
        ("single holder", "vienas savininkas turi didelę monetų dalį"),
        ("top 10", "10 didžiausių savininkų turi didelę monetų dalį"),
        ("holder concentration", "didžioji dalis monetų priklauso keliems savininkams"),
        ("high ownership", "keliems savininkams priklauso didelė monetų dalis"),
        ("mutable metadata", "monetos duomenis dar galima keisti"),
        ("freeze authority", "kūrėjas gali užšaldyti monetų pervedimus"),
        ("mint authority", "kūrėjas gali sukurti naujų monetų"),
        ("rugged", "kūrėjas anksčiau susijęs su apgaulingais projektais"),
        ("copycat", "kitos monetos kopija"),
        ("high market cap", "didelė rinkos kapitalizacija, palyginti su savininkų skaičiumi"),
        ("creator", "rizika, susijusi su monetos kūrėju"),
        ("insider", "aptikti susiję savininkai"),
    ]
    for key, translated in translations:
        if key in low:
            return translated
    return s


def radar_message(payload):
    kind = payload.get("kind") or payload.get("type") or ""
    ticker = str(payload.get("symbol") or payload.get("coin") or "?").replace("\n", " ")
    mint = str(payload.get("mint") or "").strip()
    special = kind in ("hold_alert", "buy_alert")

    if kind == "hold_alert":
        head = f"🔴 Įspėjimas: {ticker}"
    elif kind == "buy_alert":
        head = f"🟢 Galimas pirkimo signalas: {ticker}"
    else:
        head = f"🟢 Nauja moneta: {ticker}"

    lines = [head]
    if special:
        detail = payload.get("message") or payload.get("signal") or payload.get("reasons") or payload.get("reason")
        if isinstance(detail, list):
            detail = " ".join(str(x) for x in detail)
        if detail:
            lines.append(str(detail))

    info = []
    if payload.get("age_min") is not None:
        info.append(f"Amžius: {_dec(payload.get('age_min'))} min.")
    if payload.get("holders") is not None or not special:
        holders = payload.get("holders")
        info.append(f"Savininkų skaičius: {holders if holders is not None else 'nėra duomenų'}.")
    if info:
        lines.append(" ".join(info))

    price = payload.get("price_usd", payload.get("price"))
    market = ["Kaina: $" + _price(price) if _num(price) else "Kaina: nėra duomenų"]
    if _num(payload.get("liquidity_usd")):
        market.append("Likvidumas: " + _usd(payload.get("liquidity_usd")))
    elif _num(payload.get("market_cap_usd")):
        market.append("Rinkos kapitalizacija: " + _usd(payload.get("market_cap_usd")))
    elif not special:
        market.append("Likvidumas: nėra duomenų")
    link = payload.get("pumpfun_url") or payload.get("pool_url")
    if not link and mint and ":" not in mint:
        link = "https://pump.fun/coin/" + mint
    if link:
        market.append(str(link))
    lines.append(" | ".join(market))

    if payload.get("buys_5m") is not None or payload.get("sells_5m") is not None:
        b = payload.get("buys_5m")
        s = payload.get("sells_5m")
        lines.append("Per 5 min.: pirkimai " + str(b if b is not None else "?") + ", pardavimai " + str(s if s is not None else "?") + ".")
    elif not special:
        lines.append("Per 5 min.: nėra pirkimų ir pardavimų duomenų.")

    if payload.get("top10_pct") is not None or payload.get("top1_pct") is not None:
        def pct(v):
            return _dec(v) + " %" if _num(v) is not None else "nėra duomenų"
        lines.append(f"Didžiausi savininkai: top 10 – {pct(payload.get('top10_pct'))}, top 1 – {pct(payload.get('top1_pct'))}.")

    risks = payload.get("risks") or []
    if isinstance(risks, str):
        risks = [risks]
    if risks:
        extra = f" (dar {len(risks) - 1})" if len(risks) > 1 else ""
        lines.append("RugCheck įspėjimas: " + _risk(risks[0]) + extra + ".")
    elif not special:
        lines.append("RugCheck įspėjimų nerado.")

    rendered = [_esc(line) for line in lines]
    if mint and ":" not in mint:
        rendered.append("<pre>" + _esc(mint) + "</pre>")
    if not special or payload.get("age_min") is not None:
        rendered.append(_esc(RADAR_DISCLAIMER))
    rendered.append(_esc(DISCLAIMER))
    return Html("\n".join(rendered))
def runners_message(payload):
    ticker = str(payload.get("symbol") or "?").replace("\n", " ")
    network = str(payload.get("network") or "?")
    network = {"solana": "Solana", "bsc": "BSC", "eth": "Ethereum", "base": "Base"}.get(network.lower(), network)
    change = _num(payload.get("price_change_24h_pct"))
    icon = "🔴" if change is not None and change < 0 else "🟢"
    head = f"{icon} Stebėjimui: {ticker} ({network})"
    if payload.get("recovered"):
        head += " – praleistas 18:07 pranešimas"
    lines = [_esc(head), _esc("Kandidatas stebėjimui, ne pirkimo signalas.")]
    info = []
    if payload.get("age_days") is not None:
        info.append(f"Amžius: {payload['age_days']} d.")
    if payload.get("holders") is not None:
        info.append(f"Savininkų skaičius: {payload['holders']}.")
    if info:
        lines.append(_esc(" ".join(info)))
    data = []
    if _num(payload.get("price_usd")) is not None:
        data.append("Kaina: $" + _price(payload.get("price_usd")))
    if _num(payload.get("liquidity_usd")) is not None:
        data.append("Likvidumas: " + _usd(payload.get("liquidity_usd")))
    if _num(payload.get("volume_24h_usd")) is not None:
        data.append("Apyvarta per 24 val.: " + _usd(payload.get("volume_24h_usd")))
    if data:
        lines.append(_esc(" | ".join(data)))
    if payload.get("market_cap_usd") is not None:
        lines.append(_esc("Rinkos vertė: " + _usd(payload.get("market_cap_usd"))))
    move = _move(change, "24 val.") if change is not None else None
    if move:
        lines.append(_esc(move))
    if payload.get("pool_url"):
        lines.append(_esc(payload["pool_url"]))
    links = []
    for link in list(payload.get("socials") or []) + list(payload.get("websites") or []):
        if link and link not in links:
            links.append(str(link))
    if links:
        lines.append(_esc("Bendruomenė: " + " | ".join(links[:3])))
    lines.append(_esc("Prieš spręsdamas patikrink bendruomenės aktyvumą."))
    contract = str(payload.get("contract") or "").strip()
    if contract:
        lines.append("<pre>" + _esc(contract) + "</pre>")
    lines.append(_esc(DISCLAIMER))
    return Html("\n".join(lines))


def cloud_message(payload):
    kind = payload.get("kind")
    if kind == "early_signal":
        p = dict(payload)
        reasons = p.get("reasons") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        cleaned = []
        for reason in reasons:
            r = str(reason)
            r = re.sub(r"atviros pozicijos ([+-]?[\d,.]+) % per ([12]) h",
                       lambda m: "per " + m.group(2) + " val. atvirų pozicijų pokytis " + m.group(1) + " %", r)
            r = re.sub(r"apyvarta ×([\d,.]+) per 20 min", r"per 20 min. prekybos apyvarta ×\1", r)
            r = re.sub(r"apyvarta ×([\d,.]+) per 1 h", r"per valandą prekybos apyvarta ×\1", r)
            r = r.replace("Bollinger juostos susiaurėjusios (squeeze)", "kaina juda siaurame diapazone")
            r = r.replace(" (MA7/14/28 susispaudę)", "")
            r = r.replace("su apyvarta ×", "padidėjus apyvartai ×")
            r = r.replace("žemiau MA7 (2 h)", "žemiau trumpalaikio vidurkio (2 val. žvakės)")
            r = r.replace("24 h maksimumo", "24 val. aukščiausios kainos")
            r = r.replace("24 h minimumo", "24 val. žemiausios kainos")
            r = r.replace("per 24 h ", "per 24 val. pokytis ")
            r = r.replace("palaikymo", "atramos")
            cleaned.append(r[:350])
        p["reasons"] = cleaned[:3]
        text = early_message(p)
    elif kind == "solana_radar":
        p = dict(payload)
        risks = p.get("risks") or []
        if isinstance(risks, str):
            risks = [risks]
        p["risks"] = [str(x)[:250] if not isinstance(x, dict) else str(x.get("name") or x.get("description") or "")[:250] for x in risks]
        text = radar_message(p)
        # Add available community links before the contract address.
        links = [str(p[k]) for k in ("twitter_url", "telegram_url", "website_url") if p.get(k)]
        if links:
            lines = str(text).split("\n")
            at = next((i for i, line in enumerate(lines) if line.startswith("<pre>")), len(lines) - 2)
            lines.insert(at, _esc("Bendruomenė: " + " | ".join(x[:250] for x in links)))
            text = Html("\n".join(lines))
    elif kind == "runners_radar":
        text = runners_message(payload)
    else:
        direction = str(payload.get("direction") or "").upper()
        icon = "🔴" if "SHORT" in direction else ("🟢" if "LONG" in direction else "ℹ️")
        lines = [_esc(f"{icon} Kripto pranešimas: {payload.get('symbol') or '?'}")]
        detail = payload.get("message") or payload.get("note")
        if detail:
            lines.append(_esc(str(detail)[:1000]))
        for key in ("contract", "mint"):
            if payload.get(key):
                lines.append("<pre>" + _esc(payload[key]) + "</pre>")
        lines.append(_esc(DISCLAIMER))
        return Html("\n".join(lines))

    rendered = to_html(text)
    addresses = []
    for key in ("contract", "mint"):
        value = str(payload.get(key) or "").strip()
        if value and value not in addresses:
            addresses.append(value)
            block = "<pre>" + _esc(value) + "</pre>"
            if block not in rendered.split("\n"):
                lines = rendered.split("\n")
                lines.insert(max(0, len(lines) - 1), block)
                rendered = "\n".join(lines)
    if DISCLAIMER not in rendered:
        rendered += "\n" + _esc(DISCLAIMER)
    return Html(rendered)
