#!/usr/bin/env python3
"""Quantum Desk 自動更新：抓 symbols.json 標的日線，算布林反轉延續訊號，
寫出 data.json。由 GitHub Actions 每 15 分鐘執行，也可本機手動跑。
資料源：加密貨幣 Coinbase 公開 API；股票/期貨 Yahoo Finance chart API。
"""
import datetime
import json
import math
import statistics
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UA = {"User-Agent": "Mozilla/5.0"}
CRYPTO_SUFFIX = ("-USD", "-USDT", "-TWD")


def fetch_coinbase(code, days=500):
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(days=days)
    rows = {}
    cur = start
    while cur < end:
        nxt = min(end, cur + datetime.timedelta(days=300))
        url = (f"https://api.exchange.coinbase.com/products/{code}/candles"
               f"?granularity=86400&start={cur:%Y-%m-%dT%H:%M:%SZ}"
               f"&end={nxt:%Y-%m-%dT%H:%M:%SZ}")
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=30) as r:
            data = json.load(r)
        for ts, lo, hi, op, cl, vol in data:
            rows[ts] = {"ts": ts * 1000, "o": op, "h": hi, "l": lo,
                        "c": cl, "v": vol}
        cur = nxt
        time.sleep(0.3)
    return [rows[k] for k in sorted(rows)]


def fetch_yahoo(code, days=900):
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(days=days)
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(code)}?period1={int(start.timestamp())}"
           f"&period2={int(end.timestamp())}&interval=1d")
    with urllib.request.urlopen(
            urllib.request.Request(url, headers=UA), timeout=30) as r:
        data = json.load(r)
    res = data["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for i, ts in enumerate(res["timestamp"]):
        if q["close"][i] is None:
            continue
        out.append({"ts": ts * 1000, "o": q["open"][i], "h": q["high"][i],
                    "l": q["low"][i], "c": q["close"][i],
                    "v": q["volume"][i] or 0})
    # Yahoo 日線在盤中常缺當日 bar（台股尤其明顯，close 為 None 被濾掉，
    # 價格就停在前一交易日）。用 meta 的即時價覆蓋/補上形成中的日 K，
    # 讓盤中價格與訊號跟著現價走。
    meta = res.get("meta") or {}
    price, mtime = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if out and price and mtime:
        offset = meta.get("gmtoffset") or 0
        def local_date(epoch):
            return datetime.datetime.fromtimestamp(
                epoch + offset, datetime.timezone.utc).date()
        if local_date(mtime) > local_date(out[-1]["ts"] // 1000):
            out.append({"ts": mtime * 1000, "o": price, "h": price,
                        "l": price, "c": price, "v": 0})
        elif local_date(mtime) == local_date(out[-1]["ts"] // 1000):
            last = out[-1]
            last["c"] = price
            last["h"] = max(last["h"] or price, price)
            last["l"] = min(last["l"] or price, price)
    return out


def ema_series(values, period):
    k = 2 / (period + 1)
    out = [None] * len(values)
    cur = None
    for i, v in enumerate(values):
        cur = v if cur is None else v * k + cur * (1 - k)
        if i >= period - 1:
            out[i] = cur
    return out


def rsi_series(closes, period=14):
    out = [None] * len(closes)
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
        if i >= period:
            ag = statistics.fmean(gains[-period:])
            al = statistics.fmean(losses[-period:])
            out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr_series(candles, period=14):
    out = [None] * len(candles)
    trs = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        trs.append(max(c["h"] - c["l"], abs(c["h"] - p["c"]),
                       abs(c["l"] - p["c"])))
        if i >= period:
            out[i] = statistics.fmean(trs[-period:])
    return out


def adx_series(candles, period=14):
    n = len(candles)
    out = [None] * n
    trs, pdm, mdm = [], [], []
    for i in range(1, n):
        c, prev = candles[i], candles[i - 1]
        trs.append(max(c["h"] - c["l"], abs(c["h"] - prev["c"]),
                       abs(c["l"] - prev["c"])))
        up, dn = c["h"] - prev["h"], prev["l"] - c["l"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    dxs = []
    for i in range(period, len(trs)):
        tr = sum(trs[i - period:i]) or 1e-9
        pdi = 100 * sum(pdm[i - period:i]) / tr
        mdi = 100 * sum(mdm[i - period:i]) / tr
        dxs.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0)
        if len(dxs) >= period:
            out[i + 1] = statistics.fmean(dxs[-period:])
    return out


def monte_carlo(closes, stop_dist_pct, n_paths=1_000_000, horizon=90):
    """100萬次蒙地卡羅：歷史日報酬 bootstrap 重抽，算混合出場期望。
    純程式運算，不燒 token。numpy 不可用時回傳 None。"""
    try:
        import numpy as np
    except ImportError:
        return None
    import math
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 500), len(closes))
            if closes[i - 1] > 0]
    if len(rets) < 100:
        return None
    rets = np.array(rets, dtype=np.float32)
    sd = stop_dist_pct / 100.0
    tp1_lvl, tp2_lvl, stop_lvl = 1 + 0.8 * sd, 1 + 8 * sd, 1 - sd
    rng = np.random.default_rng(42)
    chunk = 100_000
    n_tp1_first = n_stop_first = n_tp2 = 0
    exp_r_sum = 0.0
    finals = []
    maxs = []
    mins = []
    for s in range(0, n_paths, chunk):
        r = rng.choice(rets, size=(chunk, horizon))
        path = np.exp(np.cumsum(r, axis=1))
        hit_tp1 = path >= tp1_lvl
        hit_stop = path <= stop_lvl
        hit_tp2 = path >= tp2_lvl
        first_tp1 = np.where(hit_tp1.any(axis=1),
                             hit_tp1.argmax(axis=1), horizon + 1)
        first_stop = np.where(hit_stop.any(axis=1),
                              hit_stop.argmax(axis=1), horizon + 1)
        first_tp2 = np.where(hit_tp2.any(axis=1),
                             hit_tp2.argmax(axis=1), horizon + 1)
        tp1_first = first_tp1 < first_stop
        stop_first = first_stop <= first_tp1
        n_tp1_first += int(tp1_first.sum())
        n_stop_first += int(stop_first.sum())
        n_tp2 += int((first_tp2 < horizon + 1).sum())
        # 混合出場期望 R：停損先到 -1R；TP1 先到出30%保本，
        # 其餘抱到 TP2(8R) 或期末價（保本下限 0）
        final_r = (path[:, -1] - 1) / sd
        rest = np.where(first_tp2 < horizon + 1, 8.0,
                        np.maximum(final_r, 0.0))
        r_out = np.where(stop_first, -1.0,
                         np.where(tp1_first, 0.3 * 0.8 + 0.7 * rest,
                                  final_r))
        exp_r_sum += float(r_out.sum())
        finals.append(path[:, -1])
        maxs.append(path.max(axis=1))
        mins.append(path.min(axis=1))
    finals = np.concatenate(finals)
    maxs = np.concatenate(maxs)
    mins = np.concatenate(mins)
    maxs_sorted = np.sort(maxs)
    mins_sorted = np.sort(mins)
    curve = []
    for lvl in np.arange(0.5, 2.005, 0.01):
        if lvl >= 1:
            prob = 1 - np.searchsorted(maxs_sorted, lvl, side="left") / len(maxs)
        else:
            prob = np.searchsorted(mins_sorted, lvl, side="right") / len(mins)
        curve.append([round(float(lvl - 1) * 100, 1), round(float(prob) * 100, 1)])
    return {"n_paths": n_paths, "horizon_days": horizon,
            "p_tp1_first": round(n_tp1_first / n_paths * 100, 1),
            "p_stop_first": round(n_stop_first / n_paths * 100, 1),
            "p_tp2": round(n_tp2 / n_paths * 100, 1),
            "exp_r": round(exp_r_sum / n_paths, 3),
            "ret_q10": round(float(np.quantile(finals, 0.1) - 1) * 100, 1),
            "ret_q50": round(float(np.quantile(finals, 0.5) - 1) * 100, 1),
            "ret_q90": round(float(np.quantile(finals, 0.9) - 1) * 100, 1),
            "curve": curve}


def evaluate(code, name, candles):
    closes = [c["c"] for c in candles]
    n = len(closes)
    # Bollinger 20, 2σ
    upper = [None] * n
    mid = [None] * n
    lower = [None] * n
    pct_b = [None] * n
    for i in range(19, n):
        w = closes[i - 19:i + 1]
        m = statistics.fmean(w)
        sd = statistics.pstdev(w)
        mid[i], upper[i], lower[i] = m, m + 2 * sd, m - 2 * sd
        pct_b[i] = (closes[i] - lower[i]) / (upper[i] - lower[i]) \
            if upper[i] > lower[i] else 0.5
    ema200 = ema_series(closes, 200)
    ema12, ema26 = ema_series(closes, 12), ema_series(closes, 26)
    macd = [(a - b) if a is not None and b is not None else None
            for a, b in zip(ema12, ema26)]
    macd_vals = [m if m is not None else 0.0 for m in macd]
    signal_line = ema_series(macd_vals, 9)
    hist = [(m - s) if m is not None and s is not None else None
            for m, s in zip(macd, signal_line)]
    rsi = rsi_series(closes)
    atr = atr_series(candles)
    adx = adx_series(candles)

    def signal_at(i):
        if i < 2 or None in (pct_b[i], pct_b[i - 1], hist[i], hist[i - 1],
                             ema200[i], adx[i]):
            return None
        if adx[i] < 25:  # v2: 趨勢強度不足不做（消融驗證）
            return None
        bw = (upper[i] - lower[i]) / mid[i] if mid[i] else 1
        if bw >= 0.14:  # v3: 帶寬過大勝率明顯下降（勝率搜尋驗證）
            return None
        side = None
        if pct_b[i - 1] <= 0 < pct_b[i]:
            side = "long"
        elif pct_b[i - 1] >= 1 > pct_b[i]:
            side = "short"
        if side is None:
            return None
        trend = "long" if closes[i] > ema200[i] else "short"
        if side != trend:
            return None
        if side == "long" and not hist[i] > hist[i - 1]:
            return None
        if side == "short" and not hist[i] < hist[i - 1]:
            return None
        return side

    i_form, i_closed = n - 1, n - 2
    sig_closed, sig_form = signal_at(i_closed), signal_at(i_form)
    i = i_form
    trend_side = "long" if ema200[i] and closes[i] > ema200[i] else "short"
    _since = i
    while _since > 0 and ema200[_since - 1] and \
            (closes[_since - 1] < ema200[_since - 1]) == (trend_side == "short"):
        _since -= 1
    trend_since = candles[_since]["ts"]
    trend_days = i - _since + 1
    trend_gap_pct = (closes[i] / ema200[i] - 1) * 100 if ema200[i] else None
    near = None
    if pct_b[i] is not None:
        if trend_side == "long" and pct_b[i] <= 0.05:
            near = "做多接近：貼下軌，等收回軌內＋MACD柱轉上"
        # 做空接近不列（負期望資訊不要）
    # 動態期望閘門：做空僅在 gate.json 開啟時列訊號（每週重算期望）
    try:
        _gate = json.loads((ROOT / "gate.json").read_text("utf-8"))
    except Exception:
        _gate = {"short_enabled": False}
    if not _gate.get("short_enabled"):
        if sig_closed == "short":
            sig_closed = None
        if sig_form == "short":
            sig_form = None
    status = ("signal_closed" if sig_closed else
              "signal_forming" if sig_form else
              "near" if near else "none")
    side = sig_closed or sig_form or trend_side
    _prev = candles[i - 10:i]
    _vols = [b["v"] for b in candles[i - 20:i] if b.get("v")]
    vol_ratio = (candles[i]["v"] / (sum(_vols) / len(_vols))
                 if _vols and candles[i].get("v") else None)
    fade = None
    if vol_ratio is not None and vol_ratio <= 1.0:
        if closes[i] < min(b["l"] for b in _prev) and trend_side == "long":
            fade = "long"   # 趨勢多+無量破底 -> 搶短多
        # 搶空期望為負，不列訊號
    fade_level = min(b["l"] for b in _prev) if fade == "long" else None
    _hi52 = max(b["h"] for b in candles[max(0, i - 250):i + 1])
    dd52 = (1 - closes[i] / _hi52) * 100 if _hi52 else None
    lowbase = ("deep" if dd52 is not None and dd52 >= 30
               else "zone" if dd52 is not None and dd52 >= 20 else None)
    # empirical analogue probabilities: similar %B in history, TP 2R vs SL 1R
    stop_dist = min(max(1.6 * (atr[i] or 0), closes[i] * 0.008),
                    closes[i] * 0.06)
    stop_pct = stop_dist / closes[i] * 100

    def prob(direction):
        hits = total = 0
        if pct_b[i] is None:
            return None
        for j in range(20, n - 20):
            if pct_b[j] is None or abs(pct_b[j] - pct_b[i]) > 0.15:
                continue
            entry = closes[j]
            tp = entry * (1 + (0.8 * stop_pct / 100) * direction)
            sl = entry * (1 - (stop_pct / 100) * direction)
            total += 1
            for k in range(j + 1, min(j + 21, n)):
                if direction > 0:
                    if candles[k]["l"] <= sl:
                        break
                    if candles[k]["h"] >= tp:
                        hits += 1
                        break
                else:
                    if candles[k]["h"] >= sl:
                        break
                    if candles[k]["l"] <= tp:
                        hits += 1
                        break
        return round(hits / total, 3) if total >= 10 else None

    series = [{"ts": candles[j]["ts"], "c": closes[j], "u": upper[j],
               "m": mid[j], "l": lower[j]}
              for j in range(max(0, n - 180), n)]
    return {
        "code": code, "name": name, "status": status, "side": side,
        "near": near, "price": closes[i],
        "bar_time": datetime.datetime.fromtimestamp(
            candles[i]["ts"] / 1000, datetime.timezone.utc).isoformat(),
        "upper": upper[i], "mid": mid[i], "lower": lower[i],
        "pct_b": pct_b[i], "ema200": ema200[i], "trend_side": trend_side,
        "trend_since": trend_since, "trend_days": trend_days,
        "trend_gap_pct": trend_gap_pct, "vol_ratio": vol_ratio,
        "fade": fade, "fade_level": fade_level, "dd52": dd52,
        "lowbase": lowbase, "hi52": _hi52,
        "rsi": rsi[i], "macd_hist": hist[i], "adx": adx[i],
        "bandwidth": (upper[i] - lower[i]) / mid[i] if mid[i] else None,
        "stop_dist_pct": round(stop_pct, 2),
        "mc": monte_carlo(closes, stop_pct),
        "prob_long_tp": prob(1), "prob_short_tp": prob(-1),
        "series": series,
    }


def main():
    cfg = json.loads((ROOT / "symbols.json").read_text(encoding="utf-8"))
    out = {"updated_at": datetime.datetime.now(
        datetime.timezone.utc).isoformat(), "symbols": [], "errors": {}}
    for item in cfg["symbols"]:
        code, name = item["code"], item.get("name", item["code"])
        try:
            candles = (fetch_coinbase(code) if code.endswith(CRYPTO_SUFFIX)
                       else fetch_yahoo(code))
            out["symbols"].append(evaluate(code, name, candles))
            print(code, "ok", out["symbols"][-1]["status"])
        except Exception as e:
            out["errors"][code] = str(e)
            print(code, "ERROR", e)
    (ROOT / "data.json").write_text(
        json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print("data.json written:", len(out["symbols"]), "symbols")


if __name__ == "__main__":
    main()
