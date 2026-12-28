#!/usr/bin/env python3
"""Hyperliquid wallet tracker: Telegram alert on every new trade + daily summary.

Usage:
  python tracker.py           # check for new trades, alert if any
  python tracker.py --daily   # send the daily summary
  python tracker.py --dry-run # print instead of sending

Env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID

Tracked wallets live in state.json. Money movements are watched too: big transfers
out, withdrawals, top-ups, liquidations, and the account being emptied. If he sends
funds straight to another Hyperliquid address, that address is tracked automatically.
"""
import html, json, os, re, sys, time, urllib.error, urllib.request
from collections import defaultdict
from datetime import datetime, timezone

DEFAULT_WALLETS = {
    "0xe81309ec9b79309e4d108ae3a92d1aa618cd6d74": "main wallet",
    "0x89da4baec446f35a1cbe17a9d1ee5c70b05ee43f": "old wallet",
}
# Top traders shortlisted from the Hyperliquid leaderboard (Nov 2026). Their alerts are
# tagged with a ⭐ and their own label so they never mix with the fund manager's.
# Money sent from these wallets to new addresses is reported but not auto-followed.
TOP_TRADERS = {
    "0x015354106478dda69c4aae3c0cf801290b738052": "Top 1 · BTC/ZEC short-seller",
    "0xfce053a5e461683454bf37ad66d20344c0e3f4c0": "Top 2 · BTC trader",
    "0x9c16bc8f1104e4d2f72267eb981fa12de7cc4a6f": "Top 3 · SOL/BTC/ETH",
    "0xf899937184168b1d9dee75acbaa3fef0f52888db": "Top 4 · SOL/BTC/ETH short-seller",
    "0x15a4f009bb324a3fb9e36137136b201e3fe0dfdb": "Top 5 · big ETH/BTC whale",
    # Funded with $6M by Top 5 on Nov 23; trades NVDA and other stock perps.
    "0xf1b1a8c5f8ef0023875891c2f931acc8df28196e": "Top 5b · whale's new wallet",
}
# Long-history traders (consistent records over many months). Tagged 🏅.
# "batch": very active wallets get one hourly digest instead of an alert per trade.
PRO_TRADERS = {
    "0x885989fd94d30c150e6eaf897090509bce4f6aa8": ("Pro A", False),
    "0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1": ("Pro D · Loco (very active)", True),
    "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05": ("Pro E", False),
    "0xd260b2216b735277da6771564a01c04856e78321": ("Pro F · Tom Riddle (active)", True),
    "0x8f25818ff64be1abee91abca70c306b33b602062": ("Pro G · steady BTC", False),
    "0x024294c53a69c1e6b39810b3fac87385752fffa1": ("Pro H · stock-perp whale (very active)", True),
}
# Wallets only you see: nothing about them goes to the subscriber channel.
# Remove a line here to share that wallet with subscribers too.
PRIVATE = {
    "0x024294c53a69c1e6b39810b3fac87385752fffa1",
}
# Wallets we stopped tracking (removed from state.json on the next run).
RETIRED = {
    "0x987163b6b482c30c2f5f3aa2760109668eb0091d",  # Pro B: no trades since early Nov, losing
    "0x2312171890250347dbf1b082bdf7950504909e92",  # Pro C: very quiet, liquidation history
}
# Your own account: set the MY_WALLET repo secret to your public address. It is stored
# in state.json under the key "me", so the address never appears in this public repo.
MY_KEY = "me"
EXTRA_DEXES = ["xyz"]  # HIP-3 dexes with stock/commodity perps (xyz:NVDA, xyz:GOLD, ...)
WALLET = None          # address currently being processed (set in main loop)
KEY = None             # its key in state.json (the address, or "me")
MIN_MOVE = 50_000      # USD; smaller transfers are ignored
SYSTEM_PREFIX = "0x2000000000000000000000000000000000"  # HyperEVM bridge addresses
API = "https://api.hyperliquid.xyz/info"
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
DRY = "--dry-run" in sys.argv


def info(body, tries=4):
    """Hyperliquid API call; waits and retries on rate limits, server hiccups and network blips."""
    req = urllib.request.Request(API, json.dumps(body).encode(), {"Content-Type": "application/json"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or i == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
        time.sleep(2 * 2 ** i)  # 2s, 4s, 8s


def load_state():
    try:
        return json.load(open(STATE))
    except FileNotFoundError:
        return {}  # first run: only future activity is reported


def wallets(state):
    """Upgrade old single-wallet state and make sure defaults are tracked."""
    now = int(time.time() * 1000)
    w = state.setdefault("wallets", {})
    for addr in RETIRED:
        w.pop(addr, None)
    for addr, label in DEFAULT_WALLETS.items():
        if addr not in w:
            w[addr] = {"label": label, "last_fill_ms": now, "last_ledger_ms": now, "peak": 0}
    for addr, label in TOP_TRADERS.items():
        if addr not in w:
            w[addr] = {"label": "⭐ " + label, "last_fill_ms": now, "last_ledger_ms": now,
                       "peak": 0, "follow": False}
    for addr, (label, batch) in PRO_TRADERS.items():
        if addr not in w:
            w[addr] = {"label": "🏅 " + label, "last_fill_ms": now, "last_ledger_ms": now,
                       "peak": 0, "follow": False, "batch": batch}
    if os.environ.get("MY_WALLET") and MY_KEY not in w:
        w[MY_KEY] = {"label": "👛 Mini Wallet", "last_fill_ms": now, "last_ledger_ms": now,
                     "peak": 0, "follow": False}
    if MY_KEY in w:
        w[MY_KEY]["label"] = "👛 Mini Wallet"
    main = w["0xe81309ec9b79309e4d108ae3a92d1aa618cd6d74"]
    if "last_fill_ms" in state:  # from the first version
        main["last_fill_ms"] = state.pop("last_fill_ms")
    return w


def shared(key):
    """True if subscribers may see this wallet (never the Mini Wallet or PRIVATE ones)."""
    return key != MY_KEY and key not in PRIVATE


def short(a):
    return a[:6] + "…" + a[-4:]


def save_state(s):
    json.dump(s, open(STATE, "w"), indent=2)


def px(x):
    x = float(x)
    return f"${x:,.2f}" if x >= 1 else f"${x:.6g}"


def usd(x):
    x = float(x)
    s = "-" if x < 0 else ""
    x = abs(x)
    return f"{s}${x/1e6:.2f}M" if x >= 1e6 else f"{s}${x/1e3:.1f}k" if x >= 1e3 else f"{s}${x:.0f}"


def equity(pf):
    """Total account value as Hyperliquid reports it (perps + spot, no double counting)."""
    h = pf.get("day", {}).get("accountValueHistory") or [[0, 0]]
    return float(h[-1][1])


def snapshot():
    cs = info({"type": "clearinghouseState", "user": WALLET})
    pf = dict(info({"type": "portfolio", "user": WALLET}))
    mids = info({"type": "allMids"})
    positions = [p["position"] for p in cs["assetPositions"]]
    ntl = float(cs["marginSummary"]["totalNtlPos"])
    for dex in EXTRA_DEXES:  # stock/commodity perps (e.g. xyz:NVDA) live on separate dexes
        try:
            x = info({"type": "clearinghouseState", "user": WALLET, "dex": dex})
            positions += [p["position"] for p in x.get("assetPositions", [])]
            ntl += float(x["marginSummary"]["totalNtlPos"])
            if x.get("assetPositions"):
                mids.update(info({"type": "allMids", "dex": dex}))
        except Exception:
            pass
    def pnl(k):
        h = pf.get(k, {}).get("pnlHistory") or [[0, 0]]
        return float(h[-1][1])
    return {
        "acct": equity(pf) or float(cs["marginSummary"]["accountValue"]),
        "ntl": ntl,
        "positions": positions,
        "pnl_day": pnl("day"), "pnl_week": pnl("week"),
        "pnl_month": pnl("month"), "pnl_all": pnl("allTime"),
        "mids": mids,
    }


def group(fills):
    g = defaultdict(lambda: {"sz": 0.0, "ntl": 0.0, "pnl": 0.0, "fee": 0.0, "t": 0, "start": None})
    for f in sorted(fills, key=lambda f: f["time"]):
        k = (f["coin"], f["dir"])
        if g[k]["start"] is None:
            g[k]["start"] = float(f.get("startPosition") or 0)
        sz = float(f["sz"])
        g[k]["sz"] += sz; g[k]["ntl"] += sz * float(f["px"])
        g[k]["pnl"] += float(f["closedPnl"]); g[k]["fee"] += float(f["fee"])
        g[k]["t"] = max(g[k]["t"], f["time"])
    return g


CRYPTO = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "HYPE": "Hyperliquid", "ZEC": "Zcash",
          "DOGE": "Dogecoin", "SUI": "Sui", "AVAX": "Avalanche", "LINK": "Chainlink",
          "ADA": "Cardano", "PUMP": "Pump.fun", "FARTCOIN": "Fartcoin", "ENA": "Ethena", "TRUMP": "Trump coin",
          "kPEPE": "Pepe", "kBONK": "Bonk", "LTC": "Litecoin", "AAVE": "Aave", "TAO": "Bittensor",
          "WLD": "Worldcoin", "XMR": "Monero", "TON": "Toncoin", "DOT": "Polkadot", "NEAR": "Near",
          "ARB": "Arbitrum", "OP": "Optimism", "APT": "Aptos", "TIA": "Celestia", "SEI": "Sei",
          "UNI": "Uniswap", "BCH": "Bitcoin Cash", "TRX": "Tron", "PENGU": "Pudgy Penguins",
          "VIRTUAL": "Virtuals", "ONDO": "Ondo", "JUP": "Jupiter", "WIF": "dogwifhat", "XPL": "Plasma"}
MARKETS = {"GOLD": "Gold", "SILVER": "Silver", "CL": "Oil (WTI)", "BRENTOIL": "Oil (Brent)",
           "NATGAS": "Natural gas", "COPPER": "Copper", "PLATINUM": "Platinum", "PALLADIUM": "Palladium",
           "URANIUM": "Uranium", "SP500": "S&P 500 index", "XYZ100": "US Tech 100 index",
           "EUR": "Euro", "JPY": "Japanese yen", "GBP": "British pound", "DXY": "US dollar index",
           "VIX": "Fear index (VIX)", "SPCX": "SpaceX stock", "JP225": "Japan 225 index", "KR200": "Korea 200 index"}
NAMES = {}
SPOT = {}  # "@272" -> ("Zcash", "ZEC", "UZEC/USDC")


def spot_pair(coin):
    """Spot markets come as '@123' or 'PURR/USDC'. Look up the real token once per run."""
    if not SPOT:
        try:
            m = info({"type": "spotMeta"})
            toks = {t["index"]: t for t in m["tokens"]}  # token ids are not list positions
            for u in m["universe"]:
                base, quote = toks.get(u["tokens"][0]), toks.get(u["tokens"][1])
                if not base or not quote:
                    continue
                full, tick = (base.get("fullName") or "").strip(), base["name"]
                if full.startswith("Unit ") and tick.startswith("U") and len(tick) > 1:
                    full, tick = full[5:], tick[1:]  # Unit-bridged coins: UBTC -> Bitcoin (BTC)
                SPOT[u["name"]] = (full or tick, tick, f"{base['name']}/{quote['name']}")
        except Exception as e:
            print(f"spotMeta error: {e!r}", file=sys.stderr)
    return SPOT.get(coin)


def asset(coin):
    """Plain-English name: 'Bitcoin (BTC)', 'Anthropic stock', 'Gold'."""
    if coin in NAMES:
        return NAMES[coin]
    if ":" in coin:  # stock / commodity markets on other exchanges (e.g. xyz:NVDA)
        tick = coin.split(":", 1)[1]
        name = MARKETS.get(tick)
        if not name:
            try:
                desc = (info({"type": "perpAnnotation", "coin": coin}, tries=2) or {}).get("description") or ""
            except Exception:  # e.g. rate limited: use the ticker now, look the name up again next time
                return f"{html.escape(tick)} stock"
            m = re.search(r"references 1 (?:share of )?(.+?)(?:,? (?:Inc\.|Corp\.|Corporation|PBC|Ltd\.?|plc|N\.V\.|S\.A\.)| Class| common| ordinary| \()", desc)
            name = f"{html.escape(m.group(1).strip(' ,'))} stock" if m else f"{html.escape(tick)} stock"
    elif coin.startswith("@") or "/" in coin:
        sp = spot_pair(coin)
        if sp:
            full, tick = sp[0], sp[1]
            full = CRYPTO.get(tick, full)
            name = html.escape(f"{full} ({tick})" if full.lower() != tick.lower() else tick)
        else:
            name = html.escape(coin)
    elif coin in CRYPTO:
        name = f"{CRYPTO[coin]} ({coin})"
    else:
        name = html.escape(coin)
    NAMES[coin] = name
    return name


def describe(d, coin, v, snap):
    """Plain-language headline. Returns (icon, title, meaning, verb).
    Selling to close an UP bet is NOT a bet on the price falling, and vice versa."""
    pos = next((p for p in snap["positions"] if p["coin"] == coin), None)
    now = float(pos["szi"]) if pos else 0.0
    left = usd(abs(float(pos["positionValue"]))) if pos else ""
    start = v["start"] or 0.0
    name = asset(coin)
    if d == "Open Long":
        verb = "Bought" if start == 0 else "Bought more"
        return ("🟢", f"{verb.upper()} · {name}",
                "New bet that the price goes UP 📈" if start == 0 else "Added to a bet that the price goes UP 📈", verb)
    if d == "Open Short":
        verb = "Shorted" if start == 0 else "Shorted more"
        return ("🔴", f"{verb.upper()} · {name}",
                "New bet that the price goes DOWN 📉" if start == 0 else "Added to a bet that the price goes DOWN 📉", verb)
    if d == "Close Long":
        full = now <= 0
        verb = "Sold all" if full else "Sold some"
        return ("⚪", f"{verb.upper()} · {name}",
                "Cashed out an UP bet. This is NOT a bet on it falling"
                + ("" if full else f". Still holding {left}"), verb)
    if d == "Close Short":
        full = now >= 0
        verb = "Closed short" if full else "Closed part of short"
        return ("⚪", f"{verb.upper()} · {name}",
                "Cashed out a DOWN bet. This is NOT a bet on it rising"
                + ("" if full else f". Still betting {left} on it falling"), verb)
    if d == "Long > Short":
        return ("🔴", f"SWITCHED TO SHORT · {name}", "Sold the UP bet and now bets the price goes DOWN 📉", "Switched to short")
    if d == "Short > Long":
        return ("🟢", f"SWITCHED TO LONG · {name}", "Closed the DOWN bet and now bets the price goes UP 📈", "Switched to long")
    verb = {"Buy": "Bought", "Sell": "Sold"}.get(d, d)
    meaning = ("Bought the real coin, no borrowing. Makes money if the price goes UP 📈" if d == "Buy" else
               "Sold real coins they owned, no borrowing" if d == "Sell" else d)
    return ("🔵", f"{verb.upper()} · {name}", meaning, verb)


# ───────────────────────── Message design ─────────────────────────
# Every alert follows the same layout:
#   ICON  TITLE                      ← what happened, in capitals
#   label · 0xabc…1234               ← whose wallet
#   ┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈
#   emoji  Field   value             ← the numbers
#   ┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈
#   ⚡ Key info (quote block)         ← one-glance summary
#   footer + buttons (wallet / chart)
LINE = "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈"


def madrid_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Madrid"))
    except Exception:
        return datetime.now(timezone.utc)


def who(ws):
    """Nickname for use inside sentences."""
    return nick(KEY, ws)[1] if KEY else ws.get("label", "wallet")


def sub(ws, addr):
    badge, name, tag = nick(KEY, ws)
    return f"{badge} <b>{name}</b>" + (f" · {tag}" if tag else "") + f" · <code>{short(addr)}</code>"


def field(emoji, name, value):
    return f"{emoji} {name}: <b>{value}</b>"


def key_info(text):
    return f"<blockquote>⚡ <b>Key info</b>\n{text}</blockquote>"


def footer():
    return f"<i>Not financial advice · {madrid_now():%H:%M} Madrid</i>"


def pct(x):
    return f"{x:+.1f}%"


def buttons(addr, coin=None):
    row = [{"text": "🔍 Wallet", "url": f"https://hypurrscan.io/address/{addr}"}]
    if coin:
        label, path = coin.split(":")[-1], coin
        sp = spot_pair(coin) if coin.startswith("@") or "/" in coin else None
        if sp:
            label, path = sp[1], sp[2]
        row.append({"text": f"📈 {label} chart", "url": f"https://app.hyperliquid.xyz/trade/{path}"})
    return [row]


# Paid subscribers get a second copy of the alerts in a private channel (PAID_CHAT_ID secret).
# It is a data feed, not advice: no opinions on whether to copy, and never your own Mini Wallet.
ADVICE = ["Risk looks low.", "Some warning signs, be careful with size.", "Several red flags. Risky to copy.",
          "Any copied positions in the same coins are in danger."]


def public(text):
    """Subscriber version: facts only, no opinions on what to do."""
    text = re.sub(r"🛡 <b>Risk: [^<]*</b>", "📊 <b>Position facts</b>", text)
    for a in ADVICE:
        text = text.replace(" " + a, "").replace(a, "")
    return text.replace("Not financial advice ·", "Data only, not financial advice ·")


def paid_chat():
    return os.environ.get("PAID_CHAT_ID", "").strip()


def send(text, kb=None, paid=False, paid_text=None):
    """Send to you; with paid=True also to the subscriber channel (if set up).
    paid_text: a different version for subscribers, when yours has things they shouldn't see."""
    targets = [(None, text)] + ([(paid_chat(), public(paid_text or text))] if paid and paid_chat() else [])
    for chat, body in targets:
        if DRY:
            extra = ("\n[" + "] [".join(b["text"] for r in kb for b in r) + "]") if kb else ""
            print(("[SUBSCRIBERS]\n" if chat else "") + body + extra + "\n" + "-" * 40)
            continue
        msg = {"text": body, "parse_mode": "HTML", "disable_web_page_preview": True}
        if kb:
            msg["reply_markup"] = {"inline_keyboard": kb}
        tg("sendMessage", msg, chat=chat)


def tg(method, msg, tries=3, chat=None):
    """Telegram call that never crashes the tracker: retries network errors, obeys flood
    limits, and if Telegram rejects the formatting it resends the alert as plain text."""
    tok = os.environ["TELEGRAM_TOKEN"]
    msg = dict(msg, chat_id=chat or os.environ["TELEGRAM_CHAT_ID"])
    for i in range(tries):
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{tok}/{method}", json.dumps(msg).encode(),
                {"Content-Type": "application/json"}), timeout=20).read()
            return True
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:200]
            if e.code == 429:  # flood limit: wait as told
                m = re.search(r'"retry_after":(\d+)', body)
                time.sleep(min(int(m.group(1)) if m else 5, 30))
            elif e.code == 400 and msg.get("parse_mode"):
                print(f"telegram rejected formatting, resending plain: {body}", file=sys.stderr)
                msg.pop("parse_mode")
                msg["text"] = re.sub(r"<[^>]+>", "", msg["text"]).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
            else:
                print(f"telegram error {e.code}: {body}", file=sys.stderr)
                return False
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            print(f"telegram network error: {e!r}", file=sys.stderr)
            time.sleep(3 * (i + 1))
    return False


def risk_read(snap, coin):
    """Rule-based, informational risk read. Not financial advice.
    Returns (level 0-2, flags, facts)."""
    flags, facts = [], {}
    pos = next((p for p in snap["positions"] if p["coin"] == coin), None)
    acct = snap["acct"] or 1
    eff = snap["ntl"] / acct
    reds = 0
    if pos:
        mid = float(snap["mids"].get(coin, pos["entryPx"]))
        facts["mid"] = mid
        facts["lev"] = pos["leverage"]["value"]
        liq = pos.get("liquidationPx")
        if liq:
            dist = abs(mid - float(liq)) / mid * 100
            facts["dist"] = dist
            dot = "🔴" if dist < 15 else "🟡" if dist < 35 else "🟢"
            reds += dist < 15
            flags.append(f"{dot} Wiped out if the price moves {dist:.0f}% the wrong way ({px(liq)})")
        share = float(pos["positionValue"]) / max(snap["ntl"], 1) * 100
        if share > 80 and len(snap["positions"]) == 1:
            flags.append("🟡 All eggs in one basket: this is the only bet")
    dot = "🔴" if eff > 5 else "🟡" if eff > 2.5 else "🟢"
    reds += eff > 5
    flags.append(f"{dot} Borrowing: bets total {eff:.1f}x the {usd(acct)} account")
    dot = "🔴" if snap["pnl_all"] < 0 else "🟢"
    reds += snap["pnl_all"] < 0
    flags.append(f"{dot} Track record: {usd(snap['pnl_all'])} all-time · {usd(snap['pnl_month'])} last 30 days")
    facts["eff"] = eff
    return min(reds, 2), flags, facts


RISK = ["🟢 Low", "🟡 Medium", "🔴 High"]


def trade_summary(ws, d, coin, v, level, facts, snap):
    name, size, what = who(ws), usd(v["ntl"]), asset(coin)
    lev = facts.get("lev")
    if d.startswith("Open"):
        way = "UP" if "Long" in d else "DOWN"
        s = (f"{name} {'added' if (v['start'] or 0) else 'put'} {size} on {what} going {way}"
             + (f", with {lev}x leverage" if lev and lev > 1 else "") + ".")
        if "dist" in facts:
            s += f" It gets wiped out if the price moves {facts['dist']:.0f}% the wrong way."
    elif d.startswith("Close"):
        way = "UP" if "Long" in d else "DOWN"
        res = f"{usd(abs(v['pnl']))} {'profit' if v['pnl'] >= 0 else 'loss'}"
        s = (f"{name} cashed out {'part of ' if v.get('partial') else ''}a bet on {what} going {way}, for a {res}. "
             f"This is an exit, not a new bet on it going {'DOWN' if way == 'UP' else 'UP'}.")
    elif ">" in d:
        s = f"{name} switched sides on {what}: now betting {size} it goes {'DOWN' if d.endswith('Short') else 'UP'}."
    elif d in ("Buy", "Sell"):
        s = (f"{name} {'bought' if d == 'Buy' else 'sold'} {size} of {what} as real coins (spot), no borrowing, "
             f"so there's no wipe-out price.")
    else:
        s = f"{name}: {d.lower()} {what} for {size}."
    tail = {0: "Risk looks low.", 1: "Some warning signs, be careful with size.",
            2: "Several red flags. Risky to copy."}[level]
    if snap["pnl_all"] < 0 and KEY != MY_KEY:
        tail += f" Heads up: this wallet is {usd(snap['pnl_all'])} all-time."
    return f"{s} {tail}"


def check_money(state, w):
    """Alert on money moving in/out, liquidations, and the account being emptied."""
    me = WALLET
    ws = state["wallets"][KEY]
    ups = info({"type": "userNonFundingLedgerUpdates", "user": me,
                "startTime": ws["last_ledger_ms"] + 1})
    head = lambda icon, title: [f"{icon} <b>{title}</b>", sub(ws, me), LINE]
    out = lambda lines, summary, kb=None, paid=True: send("\n".join(lines + [LINE, key_info(summary), footer()]),
                                                         kb or buttons(me), paid=paid and shared(KEY))
    for u in sorted(ups, key=lambda u: u["time"]):
        d = u["delta"]; t = d["type"]
        amt = float(d.get("usdcValue") or d.get("usdc") or d.get("amount") or 0)
        if t == "liquidation":
            out(head("🚨", "LIQUIDATED") + ["💀 Positions were force-closed by the exchange."],
                f"{who(ws)} got liquidated. Any copied positions in the same coins are in danger.")
        elif t == "withdraw" and amt >= MIN_MOVE:
            out(head("💸", f"WITHDRAWAL · {usd(amt)}") + [field("📤", "Amount", usd(amt)),
                "🏦 Destination: outside Hyperliquid"],
                f"{who(ws)} pulled {usd(amt)} off the exchange. A new wallet often appears with a similar deposit.")
        elif t in ("send", "spotTransfer") and amt >= MIN_MOVE:
            dest, src = d.get("destination", "").lower(), d.get("user", "").lower()
            if src == me and dest != me:
                if dest.startswith(SYSTEM_PREFIX):
                    out(head("💸", f"MOVED OFF HYPERLIQUID · {usd(amt)}") + [field("📤", "Amount", usd(amt)),
                        "🌉 Via the HyperEVM bridge"],
                        f"{who(ws)} moved {usd(amt)} off Hyperliquid, the same way the fund manager left his old wallet on Sep 17.")
                elif dest in state["wallets"]:
                    out(head("↔️", f"INTERNAL MOVE · {usd(amt)}") + [
                        f"➡️ To: <b>{state['wallets'][dest]['label']}</b> <code>{short(dest)}</code>"],
                        f"Money moved between two wallets you already track. Nothing new to follow.",
                        paid=shared(dest))  # don't reveal a private wallet as the destination
                elif not ws.get("follow", True):
                    out(head("↗️", f"SENT OUT · {usd(amt)}") + [f"➡️ To: <code>{dest}</code>"],
                        f"{who(ws)} sent {usd(amt)} to another wallet (not auto-followed for this trader).",
                        buttons(dest))
                else:
                    now = int(time.time() * 1000)
                    state["wallets"][dest] = {"label": f"🧭 Followed from {short(me)}", "last_fill_ms": now,
                                              "last_ledger_ms": now, "peak": 0}
                    out(head("🧭", f"NEW WALLET FOUND · {usd(amt)}") + [f"➡️ To: <code>{dest}</code>",
                        "✅ Now tracking it automatically"],
                        f"{who(ws)} sent {usd(amt)} to a new wallet. You'll get its trades from now on.",
                        buttons(dest))
            elif dest == me and src not in state["wallets"]:
                out(head("💰", f"FUNDS ADDED · {usd(amt)}") + [f"⬅️ From: <code>{short(src)}</code>"],
                    f"{who(ws)} topped up by {usd(amt)}. More capital often means bigger positions next.")
        elif t == "deposit" and amt >= MIN_MOVE:
            out(head("💰", f"DEPOSIT · {usd(amt)}") + [field("📥", "Amount", usd(amt))],
                f"{who(ws)} brought {usd(amt)} of new money onto Hyperliquid.")
    if ups:
        ws["last_ledger_ms"] = max(u["time"] for u in ups)
    now = time.time()
    if not ups and now - ws.get("_eq_checked", 0) < 600:
        return  # balance check every 10 min (or right away after money moves) to stay under rate limits
    ws["_eq_checked"] = now
    acct = equity(dict(info({"type": "portfolio", "user": me})))
    ws["peak"] = max(ws.get("peak", 0), acct)
    if ws["peak"] >= 1e6 and acct < 0.1 * ws["peak"] and not ws.get("emptied_alerted"):
        out(head("⚠️", "WALLET EMPTIED") + [field("📉", "Now", usd(acct)), field("🏔", "Peak", usd(ws["peak"]))],
            f"{who(ws)} drained this wallet ({usd(acct)} left of {usd(ws['peak'])}). Check the alerts above for where it went.")
        ws["emptied_alerted"] = True
    elif acct >= 0.5 * ws["peak"]:
        ws["emptied_alerted"] = False


BIG_MOVE = 100_000  # busy wallets: moves at least this size are sent instantly, smaller ones wait for the recap
BIG_MOVES = {  # wallets whose usual trade size needs a higher bar
    "0x024294c53a69c1e6b39810b3fac87385752fffa1": 250_000,  # $100k would mean up to ~30 instant alerts a day
}
RECAP_LINES = 40   # recaps longer than this are added up per market
RECAP_MERGED = 15  # ...and show only the biggest totals


def big_move():
    return BIG_MOVES.get(KEY, BIG_MOVE)


def merge_moves(pending):
    """Add up moves of the same kind in the same market, biggest total first."""
    m = {}
    for p in pending:
        k = (p["coin"], p["d"])
        if k not in m:
            m[k] = dict(p)
        else:
            for f in ("sz", "ntl", "pnl", "fee"):
                m[k][f] += p[f]
    return sorted(m.values(), key=lambda p: -p["ntl"])


def trade_card(ws, coin, d, v, snap):
    icon, head, meaning, _ = describe(d, coin, v, snap)
    level, flags, facts = risk_read(snap, coin)
    avg = v["ntl"] / v["sz"]
    closing = d.startswith("Close")
    lines = [f"{icon} <b>{head}</b>", sub(ws, WALLET), f"<i>{meaning}</i>", LINE,
             field("💵", "Amount", usd(v["ntl"])),
             field("🏷", "Sold at" if closing else "Price", px(avg))]
    if "mid" in facts:
        lines[-1] += f"  · now {px(facts['mid'])} ({pct((facts['mid'] / avg - 1) * 100)})"
    if facts.get("lev") and not closing:
        lines.append(field("⚖️", "Leverage", f"{facts['lev']}x") + f"  (gains and losses ×{facts['lev']})")
    if closing or ">" in d:
        res = v["pnl"]
        lines.append(field("✅" if res >= 0 else "❌", "Profit" if res >= 0 else "Loss", usd(abs(res))))
    lines += [LINE, f"🛡 <b>Risk: {RISK[level]}</b>"] + flags
    lines += [key_info(trade_summary(ws, d, coin, v, level, facts, snap)), footer()]
    send("\n".join(lines), buttons(WALLET, coin), paid=shared(KEY))


def send_recap(ws, pending):
    """One message with a busy wallet's small moves from the last hour."""
    snap = snapshot()
    realized = sum(p["pnl"] for p in pending)
    rows, rest = pending, []
    if len(pending) > RECAP_LINES:
        merged = merge_moves(pending)
        rows, rest = merged[:RECAP_MERGED], merged[RECAP_MERGED:]
    lines = [f"🗂 <b>HOURLY RECAP · {len(pending)} small moves</b>", sub(ws, WALLET),
             f"<i>Moves under {usd(big_move())}. Bigger ones were sent to you instantly.</i>"]
    if rows is not pending:
        lines.append("<i>Added up per market, biggest first.</i>")
    lines.append(LINE)
    for p in rows:
        icon, _, _, verb = describe(p["d"], p["coin"], p, snap)
        res = ""
        if "Close" in p["d"] or ">" in p["d"]:
            res = f" · {'profit' if p['pnl'] >= 0 else 'loss'} {usd(abs(p['pnl']))}"
        lines.append(f"{icon} {verb} <b>{usd(p['ntl'])}</b> of {asset(p['coin'])} at {px(p['ntl']/p['sz'])}{res}")
    if rest:
        lines.append(f"➕ {len(rest)} smaller totals worth {usd(sum(p['ntl'] for p in rest))}")
    lines += [LINE, field("💰", "Account", usd(snap["acct"])), field("📆", "30d PnL", usd(snap["pnl_month"]))]
    coins = sorted({asset(p["coin"]) for p in rows[:5]}) if rest else sorted({asset(p["coin"]) for p in rows})
    lines.append(key_info(f"{who(ws)} made {len(pending)} small moves this hour ({'mostly ' if rest else ''}{', '.join(coins)}). "
                          f"Cashed-out result: {usd(realized)}."))
    lines.append(footer())
    send("\n".join(lines), buttons(WALLET), paid=shared(KEY))


def check_trades(state):
    """Checked every minute for every wallet. Busy wallets (batch) get big moves instantly
    and small ones bundled into an hourly recap, so they don't flood the chat."""
    ws = state["wallets"][KEY]
    fills = info({"type": "userFillsByTime", "user": WALLET,
                  "startTime": ws["last_fill_ms"] + 1, "aggregateByTime": True})
    batch = ws.get("batch")
    if fills:
        snap = snapshot()
        for (coin, d), v in sorted(group(fills).items(), key=lambda kv: kv[1]["t"]):
            if batch and v["ntl"] < big_move():
                if not ws.get("pending"):
                    ws["pending_since"] = time.time()  # the hour starts with the first small move
                ws.setdefault("pending", []).append(dict(v, coin=coin, d=d))
            else:
                trade_card(ws, coin, d, v, snap)
        ws["last_fill_ms"] = max(f["time"] for f in fills)
    if batch and ws.get("pending") and time.time() - ws.get("pending_since", 0) >= 3600:
        send_recap(ws, ws["pending"])
        ws["pending"] = []


def pos_line(p):
    long = float(p["szi"]) > 0
    upnl = float(p["unrealizedPnl"])
    liq = p.get("liquidationPx")
    return (f"{'🟢' if long else '🔴'} <b>{asset(p['coin'])}</b> · {usd(p['positionValue'])} betting {'UP' if long else 'DOWN'}"
            f" · {p['leverage']['value']}x\n"
            f"     {'📈' if upnl >= 0 else '📉'} {'Up' if upnl >= 0 else 'Down'} <b>{usd(abs(upnl))}</b> so far · in at {px(p['entryPx'])}"
            + (f" · wiped out at {px(liq)}" if liq else ""))


def daily(state):
    now = int(time.time() * 1000)
    fills = info({"type": "userFillsByTime", "user": WALLET,
                  "startTime": now - 86_400_000, "aggregateByTime": True})
    snap = snapshot()
    if snap["acct"] < 1 and not fills:
        return
    ws = state["wallets"][KEY]
    g = group(fills)
    realized = sum(v["pnl"] for v in g.values())
    lines = [f"☀️ <b>DAILY BRIEF · {madrid_now():%a %d %b}</b>", sub(ws, WALLET), LINE,
             field("💰", "Account", usd(snap["acct"])),
             field("📅", "24h", usd(snap["pnl_day"])) + f"  ·  7d <b>{usd(snap['pnl_week'])}</b>",
             field("🗓", "30d", usd(snap["pnl_month"])) + f"  ·  all-time <b>{usd(snap['pnl_all'])}</b>",
             LINE, "<b>🔁 Trades (24h)</b>"]
    lines += [f"{describe(d, c, v, snap)[0]} {describe(d, c, v, snap)[3]} {usd(v['ntl'])} of {asset(c)}"
              + (f" · {'profit' if v['pnl'] >= 0 else 'loss'} {usd(abs(v['pnl']))}" if "Close" in d else "")
              for (c, d), v in g.items()] or ["• No trades"]
    lines += ["", "<b>📂 Bets still open</b>"]
    lines += [pos_line(p) for p in snap["positions"]] or ["• None"]
    pos = snap["positions"]
    if pos:
        big = max(pos, key=lambda p: abs(float(p["positionValue"])))
        up = float(big["unrealizedPnl"])
        summ = (f"Biggest bet: {usd(big['positionValue'])} on {asset(big['coin'])} going "
                f"{'UP' if float(big['szi']) > 0 else 'DOWN'}, {'up' if up >= 0 else 'down'} {usd(abs(up))} so far. ")
    else:
        summ = f"{who(ws)} has no open bets. "
    summ += (f"{len(g)} trades in the last 24h, cashed-out result {usd(realized)}." if fills else "No trades in the last 24h.")
    lines += [LINE, key_info(summ), footer()]
    send("\n".join(lines), buttons(WALLET), paid=shared(KEY))


# Fun, fictional nicknames (no real people). key -> (badge, nickname, short tag)
NICKNAMES = {
    "0xe81309ec9b79309e4d108ae3a92d1aa618cd6d74": ("💯", "James", "fund manager"),
    "0x89da4baec446f35a1cbe17a9d1ee5c70b05ee43f": ("💯", "James (old wallet)", "old wallet"),
    "0x015354106478dda69c4aae3c0cf801290b738052": ("⭐", "Dmitri", "Top trader #1"),
    "0xfce053a5e461683454bf37ad66d20344c0e3f4c0": ("⭐", "Oliver", "Top trader #2"),
    "0x9c16bc8f1104e4d2f72267eb981fa12de7cc4a6f": ("⭐", "Harry", "Top trader #3"),
    "0xf899937184168b1d9dee75acbaa3fef0f52888db": ("⭐", "Nikolai", "Top trader #4"),
    "0x15a4f009bb324a3fb9e36137136b201e3fe0dfdb": ("⭐", "Khalid", "Top trader #5"),
    "0x885989fd94d30c150e6eaf897090509bce4f6aa8": ("🏅", "George", "Long-time pro"),
    "0x987163b6b482c30c2f5f3aa2760109668eb0091d": ("🏅", "Thomas", "Long-time pro"),
    "0x2312171890250347dbf1b082bdf7950504909e92": ("🏅", "William", "Long-time pro"),
    "0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1": ("🏅", "Jack", "Long-time pro"),
    "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05": ("🏅", "Derek", "Long-time pro"),
    "0x024294c53a69c1e6b39810b3fac87385752fffa1": ("🏅", "Victor", "Stock whale"),
    "me": ("👛", "Mini Wallet", "your wallet"),
}


def nick(key, ws=None):
    """(badge, name, tag) for a wallet; falls back to its label."""
    if key in NICKNAMES:
        return NICKNAMES[key]
    lbl = (ws or {}).get("label", "wallet")
    return (lbl[:1] if not lbl[:1].isalnum() else "🧭", lbl.lstrip("⭐🏅👤🧭 "), "")


def send_photo(png, caption, kb=None, chat=None):
    if DRY:
        open("/tmp/weekly_preview.png", "wb").write(png)
        print(("[SUBSCRIBERS]\n" if chat else "") + "[photo saved to /tmp/weekly_preview.png]\n" + caption + "\n" + "-" * 40)
        return
    import uuid
    tok, chat = os.environ["TELEGRAM_TOKEN"], chat or os.environ["TELEGRAM_CHAT_ID"]
    b = uuid.uuid4().hex
    parts = []
    fields = {"chat_id": chat, "caption": caption, "parse_mode": "HTML"}
    if kb:
        fields["reply_markup"] = json.dumps({"inline_keyboard": kb})
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="weekly.png"\r\n'
                 f'Content-Type: image/png\r\n\r\n'.encode() + png + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    for i in range(2):
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{tok}/sendPhoto", b"".join(parts),
                {"Content-Type": f"multipart/form-data; boundary={b}"}), timeout=60).read()
            return
        except Exception as e:
            print(f"photo send failed: {e!r}", file=sys.stderr)
            time.sleep(5)
    tg("sendMessage", {"text": caption, "parse_mode": "HTML"}, chat=chat)  # chart failed twice: still send the text


def weekly_chart(rows):
    """Diverging bars of 7-day return % per wallet (so a $1M and a $50M wallet compare fairly).
    Dark theme, gains blue, losses red, dollar PnL in each label."""
    import io
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    BG, INK, MUTED, GAIN, LOSS, GRID = "#1a1a19", "#f0efec", "#c3c2b7", "#3987e5", "#e66767", "#383835"
    rows = sorted(rows, key=lambda r: r["ret"])
    vals = [r["ret"] for r in rows]
    h = 0.46 * len(rows) + 1.5
    fig, ax = plt.subplots(figsize=(8, h), dpi=200)
    fig.patch.set_facecolor(BG); ax.set_facecolor(BG)
    bars = ax.barh([r["name"] for r in rows], vals, height=0.62,
                   color=[GAIN if v >= 0 else LOSS for v in vals])
    span = max(max(abs(v) for v in vals), 1)
    for bar, r in zip(bars, rows):
        v = r["ret"]
        ax.text(v + (span * 0.03 if v >= 0 else -span * 0.03), bar.get_y() + bar.get_height() / 2,
                f"{v:+.1f}%  ({usd(r['w'])})", va="center", ha="left" if v >= 0 else "right",
                color=INK, fontsize=8.5)
    ax.axvline(0, color=MUTED, lw=1)
    lo, hi = min(vals + [0]), max(vals + [0])
    pad = max(hi - lo, 1) * 0.55
    ax.set_xlim(lo - (pad if lo < 0 else pad * 0.1), hi + (pad if hi > 0 else pad * 0.1))
    ax.xaxis.grid(True, color=GRID, lw=0.6); ax.set_axisbelow(True)
    ax.tick_params(axis="y", colors=INK, labelsize=9, length=0)
    ax.tick_params(axis="x", colors=MUTED, labelsize=8, length=0)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:+.0f}%"))
    for s in ax.spines.values():
        s.set_visible(False)
    top = 1 - 0.95 / h
    fig.text(0.03, 1 - 0.25 / h, "7-day return by wallet", color=INK, fontsize=13, fontweight="bold", va="top")
    fig.text(0.03, 1 - 0.6 / h, f"Week ending {madrid_now():%d %b %Y}  ·  blue = profit, red = loss  ·  label = return (PnL)",
             color=MUTED, fontsize=8.5, va="top")
    fig.tight_layout(rect=(0, 0, 1, top))
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


def weekly_caption(traders):
    """Lines of the weekly report caption for these wallets."""
    ranked = sorted(traders, key=lambda r: -r["ret"])
    up = sum(r["w"] > 0 for r in traders)
    total = sum(r["w"] for r in traders)
    medal = ["🥇", "🥈", "🥉"]
    cap = [f"📅 <b>WEEKLY REPORT · {madrid_now():%d %b}</b>", "",
           f"⚡ <b>{up} of {len(traders)}</b> traders were green · combined <b>{usd(total)}</b>", ""]
    cap += [f"{medal[i]} {r['name']}  <b>{r['ret']:+.1f}%</b> ({usd(r['w'])})" for i, r in enumerate(ranked[:3])]
    if ranked and ranked[-1]["ret"] < 0:
        cap.append(f"💀 {ranked[-1]['name']}  <b>{ranked[-1]['ret']:+.1f}%</b> ({usd(ranked[-1]['w'])})")
    return cap


def open_bets(traders):
    """The 'open bets right now' message for these wallets."""
    bets = [(r, p) for r in traders for p in r["pos"]]
    longs = sum(float(p["szi"]) > 0 for _, p in bets)
    shorts = len(bets) - longs
    coins = defaultdict(int)
    for _, p in bets:
        coins[p["coin"]] += 1
    mood = "betting UP 🐂" if longs > shorts * 1.5 else "betting DOWN 🐻" if shorts > longs * 1.5 else "split ⚖️"
    lines = ["📂 <b>OPEN BETS RIGHT NOW</b>", LINE,
             f"🟢 <b>{longs}</b> betting UP · 🔴 <b>{shorts}</b> betting DOWN → crowd is <b>{mood}</b>"]
    if coins:
        lines.append("🔥 Most popular: " + " · ".join(f"{asset(c)} ({n})" for c, n in
                                                   sorted(coins.items(), key=lambda kv: -kv[1])[:3]))
    lines += ["", "<b>Biggest bets</b>"]
    for r, p in sorted(bets, key=lambda rp: -abs(float(rp[1]["positionValue"])))[:5]:
        long = float(p["szi"]) > 0
        lines.append(f"{'🟢' if long else '🔴'} {r['name']} · <b>{usd(p['positionValue'])}</b> on {asset(p['coin'])} "
                     f"going {'UP' if long else 'DOWN'} ({p['leverage']['value']}x)")
    if not bets:
        lines.append("Nobody has an open position.")
    lines += [LINE, footer()]
    return "\n".join(lines)


def weekly(state):
    """Weekly report: a PnL chart (photo) with a short caption, then one 'open bets' message."""
    global WALLET, KEY
    now = int(time.time() * 1000)
    rows = []
    for key, ws in list(state["wallets"].items()):
        addr = os.environ.get("MY_WALLET", "").strip().lower() if key == MY_KEY else key
        if not addr:
            continue
        WALLET, KEY = addr, key
        try:
            snap = snapshot()
            fills = info({"type": "userFillsByTime", "user": addr,
                          "startTime": now - 7 * 86_400_000, "aggregateByTime": True})
        except Exception as e:
            print(f"weekly error on {ws.get('label', '?')}: {e!r}", file=sys.stderr)
            continue
        if snap["acct"] < 1 and not fills:
            continue
        badge, name, tag = nick(key, ws)
        rows.append({"key": key, "badge": badge, "name": name, "w": snap["pnl_week"],
                     "acct": snap["acct"], "pos": snap["positions"], "fills": len(fills)})
    if not rows:
        return
    for r in rows:  # 7-day return % on starting equity, so big and small wallets compare fairly
        start = r["acct"] - r["w"]
        r["ret"] = r["w"] / start * 100 if start > 1 else 0.0
    traders = [r for r in rows if r["key"] != MY_KEY]
    public_rows = [r for r in traders if shared(r["key"])]
    me = next((r for r in rows if r["key"] == MY_KEY), None)
    cap = weekly_caption(traders)
    sub_cap = public("\n".join(weekly_caption(public_rows)))  # no Mini Wallet, no private wallets
    if me:
        cap += ["", f"👛 Mini Wallet: <b>{me['ret']:+.1f}%</b> ({usd(me['w'])}) this week · balance {usd(me['acct'])}"]
    for chat, chart_rows, text in [(None, rows, "\n".join(cap))] + (
            [(paid_chat(), public_rows, sub_cap)] if paid_chat() and public_rows else []):
        try:
            send_photo(weekly_chart(chart_rows), text, chat=chat)
        except Exception as e:  # no matplotlib / photo failed: still send the text
            print(f"chart error: {e!r}", file=sys.stderr)
            if DRY:
                print(text)
            else:
                tg("sendMessage", {"text": text, "parse_mode": "HTML"}, chat=chat)
    # second message: where the money is positioned now
    send(open_bets(traders), paid=bool(public_rows), paid_text=open_bets(public_rows))


def weekly_due(st):
    """Mondays from 09:00 Madrid (08:00 UTC), once per week."""
    now = datetime.now(timezone.utc)
    return now.weekday() == 0 and now.hour >= 8 and st.get("last_weekly", "")[:10] != now.strftime("%Y-%m-%d")


def daily_due(st):
    """09:00 Madrid (08:00 UTC in winter; good enough year-round) and not yet sent today."""
    now = datetime.now(timezone.utc)
    return now.hour >= 8 and st.get("last_daily", "")[:10] != now.strftime("%Y-%m-%d")


def run_once(st, force_daily=False, force_weekly=False):
    global WALLET, KEY
    do_daily = force_daily or daily_due(st)
    errors = 0
    for key, ws in list(wallets(st).items()):
        KEY = key
        WALLET = os.environ["MY_WALLET"].strip().lower() if key == MY_KEY else key
        try:
            check_money(st, key)
            check_trades(st)
            if do_daily and ws.get("label") in ("main wallet", "old wallet"):
                daily(st)  # daily detail only for the fund manager; everyone is in the weekly
        except Exception as e:  # one bad wallet shouldn't stop the others
            print(f"error on {ws.get('label', '?')}: {e!r}", file=sys.stderr)
            errors += 1
    health(st, errors, len(st["wallets"]))
    if force_weekly or weekly_due(st):
        try:
            weekly(st)
        except Exception as e:
            print(f"weekly error: {e!r}", file=sys.stderr)
        st["last_weekly"] = datetime.now(timezone.utc).isoformat()
    if do_daily:
        st["last_daily"] = datetime.now(timezone.utc).isoformat()  # daily commit keeps the scheduled workflow active
    save_state(st)


def health(st, errors, total):
    """Tell the user on Telegram if the bot can't read Hyperliquid for 10+ minutes, and when it recovers."""
    h = st.setdefault("health", {"bad_since": 0, "alerted": False})
    now = time.time()
    if errors * 2 < total:  # most wallets fine
        if h["alerted"]:
            send("✅ <b>BOT RECOVERED</b>\nHyperliquid data is flowing again. Alerts are back to normal; "
                 "anything that happened during the outage is sent above or now.")
        h.update(bad_since=0, alerted=False)
    elif not h["bad_since"]:
        h["bad_since"] = now
    elif now - h["bad_since"] > 600 and not h["alerted"]:
        send("⚠️ <b>BOT HEALTH</b>\nI can't read Hyperliquid data for 10+ minutes "
             f"({errors}/{total} wallets failing). Usually their API is down or rate-limiting. "
             "No trades are lost: I'll catch up and send them as soon as it's back.")
        h["alerted"] = True


def briefing(st):
    """Midday briefing for subscribers: every tracked wallet's open bets and 7-day result.
    Facts only. Never includes the Mini Wallet or private wallets."""
    global WALLET, KEY
    order = []
    for key, ws in wallets(st).items():
        if not shared(key):
            continue
        WALLET = KEY = key
        try:
            snap = snapshot()
        except Exception as e:
            print(f"briefing error {key[:8]}: {e!r}", file=sys.stderr)
            continue
        if snap["acct"] < 1 and not snap["positions"]:
            continue  # empty wallet
        order.append((key, ws, snap, sum(abs(float(p["positionValue"])) for p in snap["positions"])))
    order.sort(key=lambda r: -r[3])
    lines = [f"📊 <b>MIDDAY BRIEFING · {madrid_now():%a %d %b}</b>",
             "Open bets of every tracked wallet, and their result over the last 7 days.", LINE]
    flat, side = [], defaultdict(float)
    for key, ws, snap, total in order:
        badge, name, _ = nick(key, ws)
        if not snap["positions"]:
            flat.append(name)
            continue
        lines.append(f"{badge} <b>{name}</b> · week <b>{'+' if snap['pnl_week'] >= 0 else '−'}{usd(abs(snap['pnl_week']))}</b>")
        pos = sorted(snap["positions"], key=lambda p: -abs(float(p["positionValue"])))
        for p in pos:
            side[(p["coin"], float(p["szi"]) > 0)] += abs(float(p["positionValue"]))
        for p in pos[:3]:
            up, u = float(p["szi"]) > 0, float(p["unrealizedPnl"])
            lines.append(f"{'🟢' if up else '🔴'} {asset(p['coin'])}: {usd(p['positionValue'])} betting "
                         f"{'UP' if up else 'DOWN'} · {p['leverage']['value']}x · "
                         f"{'+' if u >= 0 else '−'}{usd(abs(u))} open")
        if len(pos) > 3:
            rest = sum(abs(float(p["positionValue"])) for p in pos[3:])
            lines.append(f"➕ {len(pos) - 3} smaller bets worth {usd(rest)}")
        lines.append("")
    if flat:
        lines.append(f"⚪ <b>In cash, no open bets:</b> {', '.join(flat)}")
    top = sorted(side.items(), key=lambda kv: -kv[1])[:3]
    mood = "; ".join(f"{usd(v)} betting {'UP' if up else 'DOWN'} on {asset(c)}" for (c, up), v in top)
    lines += [LINE, key_info(f"Where the most money sits right now: {mood}."), footer()]
    return "\n".join(lines)


def preview(st, only_weekly=False):
    """Send one example of every alert type using live data (state is not saved)."""
    os.environ.pop("PAID_CHAT_ID", None)  # previews go to you only, never to subscribers
    import copy
    global WALLET, KEY, info
    st = copy.deepcopy(st)
    wallets(st)
    if only_weekly:
        weekly(st)
        return
    real_info = info
    MAIN = "0xe81309ec9b79309e4d108ae3a92d1aa618cd6d74"
    LOCO = "0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1"
    send("👋 <b>PREVIEW</b>\nHere's one of each alert type, using real wallet data. "
         "The money-movement alerts use example amounts.")
    WALLET = KEY = MAIN
    st["wallets"][MAIN]["last_fill_ms"] = 1794692400000  # Nov 14: SOL long opened, ETH long closed
    check_trades(st)
    WALLET = KEY = LOCO
    st["wallets"][LOCO].update(pending=[], last_fill_ms=int(time.time() * 1000) - 3 * 3600_000)
    real_time = time.time
    time.time = lambda: real_time() + 7200  # pretend the hour is up so the recap shows
    try:
        check_trades(st)
    finally:
        time.time = real_time
    EMP = "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05"  # a real spot buy from the last day, if any
    WALLET = KEY = EMP
    st["wallets"][EMP]["last_fill_ms"] = int(time.time() * 1000) - 86_400_000
    info = lambda b: ([f for f in real_info(b) if f["coin"].startswith("@")][-1:]
                      if b["type"] == "userFillsByTime" else real_info(b))
    check_trades(st)
    info = real_info
    fake = [{"time": 1, "delta": {"type": "send", "user": MAIN, "destination": "0x1111111111111111111111111111111111111111",
                                  "usdcValue": "2500000"}},
            {"time": 2, "delta": {"type": "withdraw", "usdc": "1500000"}}]
    info = lambda b: fake if b["type"] == "userNonFundingLedgerUpdates" else real_info(b)
    WALLET = KEY = MAIN
    st["wallets"][MAIN]["last_ledger_ms"] = 0
    check_money(st, MAIN)
    st["wallets"].pop("0x1111111111111111111111111111111111111111", None)
    info = real_info
    daily(st)
    weekly(st)


if __name__ == "__main__":
    st = load_state()
    if "--preview" in sys.argv and "status" in sys.argv:  # one health card: every wallet, funds, last trade
        os.environ.pop("PAID_CHAT_ID", None)
        now = int(time.time() * 1000)
        rows = []
        for key, ws in wallets(st).items():
            addr = os.environ.get("MY_WALLET", "").strip().lower() if key == MY_KEY else key
            if not addr:
                continue
            try:
                acct = equity(dict(info({"type": "portfolio", "user": addr})))
                f = info({"type": "userFillsByTime", "user": addr, "startTime": now - 7 * 86_400_000,
                          "aggregateByTime": True})
                last = max((x["time"] for x in f), default=0)
                ago = "no trades in 7d" if not last else (
                    f"last trade {(now - last) // 3_600_000}h ago" if now - last < 172_800_000
                    else f"last trade {(now - last) // 86_400_000}d ago")
                badge, name, _ = nick(key, ws)
                rows.append(f"{'🟢' if acct >= 1 else '⚪'} {badge} <b>{name}</b> · {usd(acct)} · {ago}")
            except Exception as e:
                rows.append(f"⚠️ {ws.get('label', key)}: couldn't read ({e!r})")
        send("\n".join(["🩺 <b>BOT STATUS</b>", LINE, *rows, LINE,
                         "✅ Watching every wallet every minute. Trades alert within 1–2 min; "
                         "Busy wallets' smaller moves come as an hourly recap.", footer()]))
        sys.exit(0)
    if "--preview" in sys.argv and ("briefing" in sys.argv or "briefing-me" in sys.argv):
        text = briefing(st)
        if "briefing" in sys.argv and paid_chat():  # subscribers get the facts-only version
            tg("sendMessage", {"text": public(text), "parse_mode": "HTML"}, chat=paid_chat())
            send("✅ Midday briefing posted to the subscriber channel.")
        else:
            send(public(text))  # exactly what subscribers would see
        sys.exit(0)
    if "--preview" in sys.argv and "channel" in sys.argv:  # test + welcome post for the subscriber channel
        if not paid_chat():
            print("PAID_CHAT_ID secret is empty", file=sys.stderr)
            sys.exit(1)
        ok = tg("sendMessage", {"parse_mode": "HTML", "text": "\n".join([
            "👋 <b>Welcome to Derek Tracker</b>", LINE,
            "You'll get a live alert within about 1–2 minutes whenever one of the tracked Hyperliquid "
            "wallets trades or moves money, plus:",
            "☀️ a daily brief on the main wallet",
            "📅 a weekly report with a chart of every wallet",
            "", "Every alert ends with a ⚡ <b>Key info</b> line that sums it up in plain words.", LINE,
            "<i>Data only: this channel reports public blockchain activity. It is not financial advice, "
            "an investment recommendation or a trading signal. Past results don't predict future results.</i>"])},
            chat=paid_chat())
        send("✅ Subscriber channel test: the welcome post went through." if ok else
             "❌ Subscriber channel test failed. Check the bot is an admin with 'Post messages' on.")
        sys.exit(0 if ok else 1)
    if "--preview" in sys.argv:
        preview(st, only_weekly="weekly" in sys.argv)
        sys.exit(0)
    minutes = int(sys.argv[sys.argv.index("--loop") + 1]) if "--loop" in sys.argv else 0
    end = time.time() + minutes * 60
    run_once(st, force_daily="--daily" in sys.argv, force_weekly="--weekly" in sys.argv)
    while time.time() + 60 < end:  # keep polling every minute (GitHub's cron is often late)
        time.sleep(60)
        run_once(st)
