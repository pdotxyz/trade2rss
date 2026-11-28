"""Python port of TradingView "PCA Risk Indicator" (© Julien-PH, MPL-2.0).

Default inputs, Risk Indicator = PC1, display = 'Centered Reduced'. Returns the last bar's value.
NaN plays the role of Pine's `na` (division by zero -> na).
"""
import numpy as np

nan = np.nan


def _div(a, b):
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.true_divide(a, b)
    return np.where(np.isfinite(r), r, nan)


def shift(x, k):
    out = np.full(len(x), nan)
    out[k:] = x[:-k]
    return out


def change(x):
    return x - shift(x, 1)


def _roll(x, n, f):
    out = np.full(len(x), nan)
    for i in range(n - 1, len(x)):
        out[i] = f(x[i - n + 1:i + 1])
    return out


def sma(x, n): return _roll(x, n, np.mean)
def rsum(x, n): return _roll(x, n, np.sum)
def stdev(x, n): return _roll(x, n, np.std)  # Pine ta.stdev is the population stdev
def highest(x, n): return _roll(x, n, np.max)
def lowest(x, n): return _roll(x, n, np.min)
def highestbars(x, n): return _roll(x, n, lambda w: -int(np.argmax(w[::-1])))
def lowestbars(x, n): return _roll(x, n, lambda w: -int(np.argmin(w[::-1])))


def ema(x, n):
    """Pine ta.ema: seeded with the first non-na source value."""
    a, out, prev = 2 / (n + 1), np.full(len(x), nan), nan
    for i, v in enumerate(x):
        prev = v if np.isnan(prev) else a * v + (1 - a) * prev
        out[i] = prev
    return out


def rma(x, n):
    """Pine ta.rma: seeded with sma(n)."""
    a, s, out, prev = 1 / n, sma(x, n), np.full(len(x), nan), nan
    for i, v in enumerate(x):
        prev = s[i] if np.isnan(prev) else a * v + (1 - a) * prev
        out[i] = prev
    return out


def nz(x, d=0.0): return np.where(np.isnan(x), d, x)
def mmn(x): return nz(np.clip(x, 0, 100), 50)  # MaxMinNz


def ffill(x):
    out, last = x.copy(), nan
    for i, v in enumerate(out):
        if np.isnan(v):
            out[i] = last
        else:
            last = v
    return out


def rsi(x, n):
    ch = change(x)
    up, dn = rma(np.where(np.isnan(ch), nan, np.maximum(ch, 0)), n), rma(np.where(np.isnan(ch), nan, np.maximum(-ch, 0)), n)
    return np.where(dn == 0, 100.0, np.where(up == 0, 0.0, 100 - 100 / (1 + _div(up, dn))))


def stoch(src, h, l, n):
    return 100 * _div(src - lowest(l, n), highest(h, n) - lowest(l, n))


def _divergence(ind, close, bull, length=100, conf=1):
    """isInBullDivergence / isInBearDivergence with confirm=true, confLength=1, pivot left=3."""
    n, out = len(ind), np.zeros(len(ind))
    for i in range(4 + conf, n):
        j = i - conf  # pivot candidate bar
        left = ind[j - 3:j]
        if bull:
            pivot = ind[j] != 0 and np.all(ind[j] < left) and np.all(ind[j] < ind[j + 1:i + 1]) and ind[i] < 50
        else:
            pivot = ind[j] != 0 and np.all(ind[j] > left) and np.all(ind[j] > ind[j + 1:i + 1]) and ind[i] > 50
        if not pivot:
            continue
        ext, div = ind[j], 0
        for k in range(1 + conf, length + conf + 1):
            if i - k - 1 < 0:
                break
            a, b = ind[i - k], ind[i - k - 1]
            if (bull and ext > a and a < b) or (not bull and ext < a and a > b):
                ext = a
                if (bull and close[i - k] > close[j]) or (not bull and close[i - k] < close[j]):
                    div = k
        out[i] = div
    return out


PC1 = dict(wt1=0.28057677, wt2=0.26604956, wtDelta=0.09335345, hac=0.27042294, aroonUp=0.2242386,
           aroonDown=0.21645523, stc=0.22345921, rsi=0.27158859, k=0.21072071, d=0.20982997,
           kdDelta=0.0288154, rvi=0.21184407, tsi=0.22443242, bb=0.27157343, wr=0.26881983,
           mom=0.15357979, tds=0.21931816, mfi=0.16602267, cmf=0.17098777, oscDiv=0.06303232)


def pca_ri(o, h, l, c, v):
    o, h, l, c, v = (np.asarray(x, float) for x in (o, h, l, c, v))
    n, hlc3, ind = len(c), (h + l + c) / 3, {}

    # WaveTrend (9, 12, ampl 0.5, offset 50)
    esa = ema(hlc3, 9)
    ci = _div(hlc3 - esa, 0.015 * ema(np.abs(hlc3 - esa), 9))
    ind["wt1"] = mmn(ema(ci, 12) * 0.5 + 50)
    ind["wt2"] = nz(sma(ind["wt1"], 3), 50)
    ind["wtDelta"] = mmn((ind["wt1"] - ind["wt2"]) * 4 + 50)

    # Heikin Ashi count (1.15)
    ha_c = (o + h + l + c) / 4
    ha_o = np.empty(n)
    ha_o[0] = (o[0] + c[0]) / 2
    for i in range(1, n):
        ha_o[i] = (ha_o[i - 1] + ha_c[i - 1]) / 2
    hac, L = np.empty(n), 1.15
    hac[0] = 50
    for i in range(1, n):
        p = hac[i - 1]
        hac[i] = p / L + 100 * (L - 1) / L if ha_c[i] > ha_o[i] else p / L if ha_c[i] < ha_o[i] else p
    ind["hac"] = hac

    # Aroon (14, 14)
    ind["aroonUp"] = 100 * (highestbars(h, 15) + 14) / 14
    ind["aroonDown"] = -100 * (lowestbars(l, 15) + 14) / 14 + 100

    # Schaff Trend Cycle (10, 23, 50)
    m = ema(c, 23) - ema(c, 50)
    kst = nz(ffill(stoch(m, m, m, 10)))
    dst = ema(kst, 3)
    kd = nz(ffill(stoch(dst, dst, dst, 3)))
    ind["stc"] = np.clip(ema(kd, 3), 0, 100)

    # RSI 14, Stoch RSI (14, 4, 4)
    r = rsi(c, 14)
    ind["rsi"] = r
    ind["k"] = sma(stoch(r, r, r, 14), 4)
    ind["d"] = sma(ind["k"], 4)
    ind["kdDelta"] = mmn(ind["k"] - ind["d"] + 50)

    # RVI (10, 14)
    sd, ch = stdev(c, 10), change(c)
    up, lo = ema(np.where(ch <= 0, 0, sd), 14), ema(np.where(ch > 0, 0, sd), 14)
    ind["rvi"] = _div(up, up + lo) * 100

    # TSI (25, 13, ampl 80, offset 50)
    ind["tsi"] = mmn(80 * _div(ema(ema(ch, 25), 13), ema(ema(np.abs(ch), 25), 13)) + 50)

    # Bollinger ratio (20, 3)
    basis, dev = sma(c, 20), 3 * stdev(c, 20)
    ind["bb"] = mmn(_div(c - (basis - dev), 2 * dev) * 100)

    # Williams %R (21), Momentum (10)
    ind["wr"] = _div(c - lowest(l, 21), highest(h, 21) - lowest(l, 21)) * 100
    ind["mom"] = mmn((_div(c, shift(c, 10)) - 1) * 100 + 50)

    # TD Sequential (4, 13)
    tds, u, dn = np.empty(n), 0, 0
    for i in range(n):
        u = u + 1 if i >= 4 and c[i] > c[i - 4] else 0
        dn = dn - 1 if i >= 4 and c[i] < c[i - 4] else 0
        tds[i] = ((u + dn) / 13 + 1) * 50
    ind["tds"] = mmn(tds)

    # MFI (hlc3, 14), CMF (21, ampl 150, offset 50)
    chs = change(hlc3)
    upper, lower = rsum(v * np.where(chs <= 0, 0, hlc3), 14), rsum(v * np.where(chs >= 0, 0, hlc3), 14)
    ind["mfi"] = nz(100 - 100 / (1 + _div(upper, lower)), 50)
    mult = np.where(h == l, 0, _div((c - l) - (h - c), h - l))
    ind["cmf"] = mmn(_div(rsum(mult * v, 21), rsum(v, 21)) * 150 + 50)

    # Oscillator divergence on HA Count (slope 4)
    bull_div, bear_div = _divergence(hac, c, True), _divergence(hac, c, False)
    bo, be = np.empty(n), np.empty(n)
    bo[0], be[0] = 100, 0
    for i in range(1, n):
        bo[i] = 0 if bull_div[i] > 0 else min(bo[i - 1] * (2 if bear_div[i] > 0 else 1) + 4, 100)
        be[i] = 100 if bear_div[i] > 0 else max(be[i - 1] / (2 if bull_div[i] > 0 else 1) - 4, 0)
    ind["oscDiv"] = (bo + be) / 2

    pc1 = sum(ind[key] * w for key, w in PC1.items()) / len(PC1)
    val = pc1[-1] * 5.7 - 8
    return None if np.isnan(val) else float(val)
