"""
stop_study.py - בדיקת שיטות Stop לפי תבנית, על נתוני העבר של המניות שלך.

מריץ את גלאי התבניות של הסקאנר (find_v9_pattern_candidates) בכל יום היסטורי, ובכל סיגנל ENTRY_READY מדמה את אותה
עסקה עם כמה שיטות Stop, ומשווה ביניהן לכל משפחת תבניות בנפרד. הכול רץ מקומית אצלך, שום דבר לא נשלח החוצה
חוץ מהורדת מחירים מ-Yahoo (כמו שהסקאנר עושה).

שימוש (מהתיקייה שבה נמצא stock_scanner_unified.py):
    python stop_study.py --tickers-file tickers.txt --years 5 --hold 40 --step 2

tickers.txt: טיקר בכל שורה (מומלץ 100-300 מהיקום שלך).
פלט: stop_study_report.txt, stop_study_trades.csv

הנחות (חשוב לקרוא את הדוח לאור זה):
  * כניסה בסגירת יום הסיגנל. סימולציה מתחילה ביום שאחריו.
  * יציאה: Stop (פער פתיחה = ביצוע בפתיחה, אחרת במחיר ה-Stop פחות slippage), יעד הגלאי, או יציאה בזמן אחרי --hold ימים.
    ביום שבו גם ה-Stop וגם היעד נפגעים, נחשב Stop (שמרני).
  * לא משוחזר Exit Intelligence / Profit Protection של הסקאנר, כלומר זו השוואה בין Stop-ים, לא בין אסטרטגיות יציאה.
  * בחירת שיטה לכל משפחה נעשית על התקופה הראשונה (train) ונמדדת על השנייה (test). רק ה-test קובע.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------------------------- families
FAMILIES = {
    "Flat Base": "BREAKOUT", "Darvas": "BREAKOUT", "VCP": "BREAKOUT",
    "Pullback": "PULLBACK", "Retest": "RETEST",
}
# [min ATR, max ATR] distance allowed for the "smart" stops, by family (initial hypotheses, chosen BEFORE seeing data)
ATR_BAND = {"BREAKOUT": (1.5, 3.0), "PULLBACK": (1.2, 2.5), "RETEST": (1.0, 2.0)}
LIVE_GATE = {"BREAKOUT": (0.07, 0.10), "PULLBACK": (0.0, 0.12), "RETEST": (0.0, 0.12)}  # as in scanner v9.8.0


def family_of(name: str) -> str:
    for key, fam in FAMILIES.items():
        if key.lower() in str(name).lower():
            return fam
    return "OTHER"


def pattern_label(name: str) -> str:
    for key in FAMILIES:
        if key.lower() in str(name).lower():
            return key
    return str(name)


# ---------------------------------------------------------------------------------------------- levels
def swing_levels(df: pd.DataFrame, lookback: int = 80, wing: int = 3):
    """Pivot lows (supports) and pivot highs (resistances) from the last `lookback` bars, confirmed by `wing` bars each side.
    The most recent `wing` bars cannot be pivots (not confirmed yet) - no look-ahead."""
    w = df.iloc[-lookback:]
    lows, highs = w["Low"].to_numpy(), w["High"].to_numpy()
    sup, res = [], []
    for i in range(wing, len(w) - wing):
        if lows[i] == lows[i - wing:i + wing + 1].min():
            sup.append(float(lows[i]))
        if highs[i] == highs[i - wing:i + wing + 1].max():
            res.append(float(highs[i]))
    return sup, res


def atr14(df: pd.DataFrame) -> float:
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    v = tr.rolling(14).mean().iloc[-1]
    return float(v) if v == v and v > 0 else float("nan")


# ---------------------------------------------------------------------------------------------- stop methods
def _clamp(stop: float, entry: float, atr: float, kmin: float, kmax: float) -> float:
    """Keep stop between kmin and kmax ATR below entry."""
    return min(max(stop, entry - kmax * atr), entry - kmin * atr)


def stop_current(t) -> float:
    return t["struct_stop"]


def make_atr(k: float) -> Callable:
    return lambda t: t["entry"] - k * t["atr"]


def stop_support(t) -> float:
    """Highest pivot-low support that is at least 1 ATR below entry, minus 0.25 ATR; fallback 2 ATR."""
    ok = [s for s in t["supports"] if s <= t["entry"] - 1.0 * t["atr"]]
    base = (max(ok) - 0.25 * t["atr"]) if ok else t["entry"] - 2.0 * t["atr"]
    return base


def stop_smart_struct(t) -> float:
    kmin, kmax = ATR_BAND.get(t["family"], (1.5, 3.0))
    return _clamp(t["struct_stop"], t["entry"], t["atr"], kmin, kmax)


def stop_smart_support(t) -> float:
    """Best (highest) of the pattern structure and the nearest support, then ATR band by family."""
    kmin, kmax = ATR_BAND.get(t["family"], (1.5, 3.0))
    cands = [t["struct_stop"]]
    ok = [s for s in t["supports"] if s <= t["entry"] - kmin * t["atr"]]
    if ok:
        cands.append(max(ok) - 0.25 * t["atr"])
    return _clamp(max(cands), t["entry"], t["atr"], kmin, kmax)


METHODS: dict[str, Callable] = {
    "CURRENT (מבנה התבנית)": stop_current,
    "ATR x1.5": make_atr(1.5),
    "ATR x2.0": make_atr(2.0),
    "ATR x2.5": make_atr(2.5),
    "ATR x3.0": make_atr(3.0),
    "תמיכה (pivot low)": stop_support,
    "חכם: מבנה + טווח ATR": stop_smart_struct,
    "חכם: מבנה/תמיכה + טווח ATR": stop_smart_support,
}
BASELINE = "CURRENT (מבנה התבנית)"


# ---------------------------------------------------------------------------------------------- trade simulation
def simulate(fut: pd.DataFrame, entry: float, stop: float, target: Optional[float], hold: int, slip: float):
    """Returns (ret_pct_as_fraction, exit_kind, days). `fut` = bars AFTER the signal day."""
    if not (stop < entry):
        return None
    n = min(hold, len(fut))
    if n < hold:  # incomplete trade: not enough future bars, skip so all methods use the same trades
        return None
    for i in range(n):
        o, h, l = float(fut["Open"].iloc[i]), float(fut["High"].iloc[i]), float(fut["Low"].iloc[i])
        if o <= stop:
            return (o * (1 - slip)) / entry - 1, "STOP", i + 1
        if l <= stop:
            return (stop * (1 - slip)) / entry - 1, "STOP", i + 1
        if target and h >= target:
            return target / entry - 1, "TARGET", i + 1
    return float(fut["Close"].iloc[n - 1]) / entry - 1, "TIME", n


# ---------------------------------------------------------------------------------------------- data
def load_prices(ticker: str, years: int, cache: str) -> Optional[pd.DataFrame]:
    path = os.path.join(cache, f"{ticker}.csv")
    if os.path.exists(path):
        try:
            return pd.read_csv(path, index_col=0, parse_dates=True)
        except Exception:
            pass
    try:
        import yfinance as yf
        df = yf.download(ticker, period=f"{years + 2}y", interval="1d", auto_adjust=True, progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
        if len(df) < 300:
            return None
        os.makedirs(cache, exist_ok=True)
        df.to_csv(path)
        return df
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------- collection
def collect_trades(scanner, tickers, prices, spy, hold, step, cooldown, years, log=print):
    rows = []
    for k, tk in enumerate(tickers, 1):
        df = prices.get(tk)
        if df is None:
            continue
        n = len(df)
        start = max(200, n - int(years * 252) - hold)
        last_sig: dict[str, int] = {}
        for t in range(start, n - hold - 1, step):
            window = df.iloc[max(0, t - 400):t + 1]
            spy_w = spy.loc[:window.index[-1]].iloc[-400:] if spy is not None else None
            try:
                cands = scanner.find_v9_pattern_candidates(tk, window, spy_df=spy_w)
            except Exception:
                continue
            for c in cands:
                if c.status != scanner.ENTRY_READY or not c.entry or not c.stop:
                    continue
                label = pattern_label(c.pattern_name)
                if t - last_sig.get(label, -10**9) < cooldown:
                    continue
                last_sig[label] = t
                a = atr14(window)
                if not (a == a):
                    continue
                sup, res = swing_levels(window)
                entry = float(c.entry)
                res_above = [r for r in res if r > entry]
                fam = family_of(c.pattern_name)
                risk = (entry - c.stop) / entry
                lo, hi = LIVE_GATE.get(fam, (0.0, 0.12))
                rows.append({
                    "ticker": tk, "date": window.index[-1], "pattern": label, "family": fam,
                    "entry": entry, "struct_stop": float(c.stop), "target": float(c.target) if c.target else None,
                    "atr": a, "atr_pct": a / entry * 100, "supports": sup,
                    "res_room_atr": ((min(res_above) - entry) / a) if res_above else float("nan"),
                    "struct_risk_pct": risk * 100, "live_gate": lo - 1e-9 <= risk <= hi + 1e-9,
                    "_fut": df.iloc[t + 1:t + 1 + hold],
                })
        if k % 10 == 0:
            log(f"  {k}/{len(tickers)} tickers, {len(rows)} signals so far")
    return rows


def evaluate(rows, hold, slip):
    """One record per (trade, method)."""
    out = []
    for r in rows:
        for name, fn in METHODS.items():
            try:
                stop = float(fn(r))
            except Exception:
                continue
            if not (stop == stop) or stop <= 0:
                continue
            res = simulate(r["_fut"], r["entry"], stop, r["target"], hold, slip)
            if res is None:
                continue
            ret, kind, days = res
            risk = (r["entry"] - stop) / r["entry"]
            end_close = float(r["_fut"]["Close"].iloc[hold - 1]) / r["entry"] - 1
            out.append({
                "ticker": r["ticker"], "date": r["date"], "pattern": r["pattern"], "family": r["family"],
                "method": name, "stop": stop, "risk_pct": risk * 100, "ret_pct": ret * 100,
                "R": ret / risk if risk > 0 else float("nan"), "exit": kind, "days": days,
                "shakeout": (kind == "STOP" and end_close > 0), "live_gate": r["live_gate"],
                "atr_pct": r["atr_pct"], "res_room_atr": r["res_room_atr"],
            })
    return pd.DataFrame(out)


# ---------------------------------------------------------------------------------------------- reporting
def summarize(g: pd.DataFrame) -> dict:
    n = len(g)
    if n == 0:
        return {}
    wins = g["ret_pct"] > 0
    gp, gl = g.loc[wins, "ret_pct"].sum(), -g.loc[~wins, "ret_pct"].sum()
    stopped = g["exit"] == "STOP"
    return {
        "n": n, "win%": wins.mean() * 100, "avg_ret%": g["ret_pct"].mean(),
        "avg_loss%": g.loc[~wins, "ret_pct"].mean() if (~wins).any() else 0.0,
        "avg_R": g["R"].mean(), "PF": (gp / gl) if gl > 0 else float("inf"),
        "stopped%": stopped.mean() * 100,
        "shakeout%": (g.loc[stopped, "shakeout"].mean() * 100) if stopped.any() else 0.0,
        "med_stop%": g["risk_pct"].median(),
    }


def fmt_table(rows: list[tuple[str, dict]]) -> str:
    cols = ["n", "win%", "avg_ret%", "avg_loss%", "avg_R", "PF", "stopped%", "shakeout%", "med_stop%"]
    head = f"{'שיטה':34s}" + "".join(f"{c:>11s}" for c in cols)
    lines = [head]
    for name, s in rows:
        if not s:
            continue
        lines.append(f"{name[:34]:34s}" + "".join(
            f"{s[c]:>11.0f}" if c == "n" else f"{s[c]:>11.2f}" for c in cols))
    return "\n".join(lines)


def build_report(ev: pd.DataFrame, hold, split_date) -> str:
    out = []
    out.append(f"בדיקת Stop | החזקה {hold} ימים | {ev[['ticker','date','pattern']].drop_duplicates().shape[0]} סיגנלים | "
               f"פיצול train/test בתאריך {split_date:%Y-%m-%d}")
    out.append("PF = profit factor על תשואות באחוזים. shakeout% = מתוך העסקאות שנפגעו ב-Stop, כמה היו חיוביות בסוף ההחזקה.")
    out.append("avg_R = תשואה חלקי הסיכון של אותה שיטה (מנרמל גודל פוזיציה לפי סיכון).\n")

    def block(title, d):
        out.append(f"--- {title} ---")
        out.append(fmt_table([(m, summarize(d[d.method == m])) for m in METHODS]))
        gate = d[(d.method == BASELINE) & d.live_gate]
        if len(gate):
            out.append(fmt_table([("CURRENT, רק מה שעובר שער חי", summarize(gate))]).split("\n", 1)[1])
        out.append("")

    out.append("=================== כל התבניות ===================")
    block("כל התקופה", ev)
    verdict = []
    for pat in sorted(ev.pattern.unique()):
        d = ev[ev.pattern == pat]
        tr, te = d[d.date < split_date], d[d.date >= split_date]
        out.append(f"=================== {pat} ===================")
        block("כל התקופה", d)
        if len(tr) and len(te):
            scores = {m: tr[tr.method == m]["R"].mean() for m in METHODS if len(tr[tr.method == m]) >= 15}
            if scores:
                best = max(scores, key=scores.get)
                s_te_best, s_te_base = summarize(te[te.method == best]), summarize(te[te.method == BASELINE])
                out.append(f"נבחר ב-train: {best}  (avg_R train {scores[best]:.2f})")
                out.append(fmt_table([(f"TEST: {best}", s_te_best), ("TEST: CURRENT", s_te_base)]))
                out.append("")
                if s_te_best and s_te_base:
                    verdict.append((pat, best, s_te_best["avg_R"] - s_te_base["avg_R"], s_te_best["n"]))
        # resistance room
        base = d[d.method == BASELINE].copy()
        base = base[base.res_room_atr.notna()]
        if len(base) >= 30:
            base["room"] = pd.cut(base.res_room_atr, [-1, 2, 4, 1e9], labels=["<2 ATR", "2-4 ATR", ">4 ATR"])
            out.append("ביצועי CURRENT לפי המרחק להתנגדות הקרובה:")
            out.append(base.groupby("room", observed=True).agg(n=("ret_pct", "size"), win=("ret_pct", lambda x: (x > 0).mean() * 100),
                                                               avg_ret=("ret_pct", "mean")).round(2).to_string())
            out.append("")
    out.append("=================== סיכום (רק test) ===================")
    for pat, best, diff, n in verdict:
        out.append(f"{pat:12s} הנבחר: {best:30s} הפרש avg_R מול CURRENT ב-test: {diff:+.2f}  (n={n})")
    out.append("\nכלל החלטה מוצע: משנים תבנית רק אם ההפרש חיובי ב-test, יש לפחות ~40 עסקאות, והשיפור לא נעלם כשמריצים עם --hold אחר.")
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers-file", required=True)
    ap.add_argument("--scanner", default="stock_scanner_unified.py")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--hold", type=int, default=40)
    ap.add_argument("--step", type=int, default=2, help="סורק כל N ימי מסחר (גדול יותר = מהיר יותר)")
    ap.add_argument("--cooldown", type=int, default=10, help="ימי מסחר בין שני סיגנלים של אותה תבנית באותה מניה")
    ap.add_argument("--slip", type=float, default=0.001)
    ap.add_argument("--cache", default="stop_study_cache")
    ap.add_argument("--out", default="stop_study_report.txt")
    a = ap.parse_args(argv)

    os.environ.setdefault("TWELVEDATA_API_KEYS", "offline-study")  # נדרש רק כדי שהייבוא של הסקאנר יעבוד; לא נשלחות קריאות
    here = os.path.dirname(os.path.abspath(a.scanner))
    sys.path.insert(0, here)
    mod = os.path.splitext(os.path.basename(a.scanner))[0]
    scanner = __import__(mod)

    tickers = [t.strip().upper() for t in open(a.tickers_file, encoding="utf-8") if t.strip() and not t.startswith("#")]
    print(f"מוריד נתונים ל-{len(tickers)} טיקרים...")
    prices = {t: load_prices(t, a.years, a.cache) for t in tickers}
    spy = load_prices("SPY", a.years, a.cache)
    ok = [t for t in tickers if prices.get(t) is not None]
    print(f"{len(ok)} טיקרים עם נתונים. אוסף סיגנלים (זה יכול לקחת זמן)...")

    rows = collect_trades(scanner, ok, prices, spy, a.hold, a.step, a.cooldown, a.years)
    if not rows:
        print("לא נמצאו סיגנלים.")
        return 1
    ev = evaluate(rows, a.hold, a.slip)
    if ev.empty:
        print("אין עסקאות שלמות להערכה.")
        return 1
    split = ev["date"].sort_values().iloc[len(ev) // 2]
    report = build_report(ev, a.hold, split)
    open(a.out, "w", encoding="utf-8").write(report)
    ev.drop(columns=[]).to_csv("stop_study_trades.csv", index=False, encoding="utf-8-sig")
    print(report)
    print(f"\nנשמר: {a.out}, stop_study_trades.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
