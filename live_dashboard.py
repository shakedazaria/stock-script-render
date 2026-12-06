"""
live_dashboard.py — דשבורד חי לפוזיציות סווינג (Streamlit)

קורא את scanner_state/open_positions.json (ו-qqq_reversal_state.json) מה-repo הפרטי דרך GitHub Contents API,
ומעדכן מחירים חיים כל 60 שניות (Finnhub, עם גיבוי yfinance).

Secrets (Streamlit Cloud -> App settings -> Secrets, או משתני סביבה):
    GITHUB_TOKEN    = "..."          # Fine-grained token, הרשאת Contents: Read-only על ה-repo בלבד
    GITHUB_REPO     = "username/repo"
    GITHUB_BRANCH   = "main"         # אופציונלי
    FINNHUB_API_KEY = "..."
"""
from __future__ import annotations

import html
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

POSITIONS_PATH = "scanner_state/open_positions.json"
QQQ_STATE_PATH = "scanner_state/qqq_reversal_state.json"
MAX_POSITIONS = 20
REFRESH = "60s"
TZ = ZoneInfo("Asia/Jerusalem")
HTTP_TIMEOUT = 10

st.set_page_config(page_title="מעקב סווינג חי", page_icon="📈", layout="wide")


# ----------------------------------------------------------------------------- config (never shown in UI)
def _secret(name: str, default: str = "") -> str:
    try:
        if name in st.secrets:
            value = st.secrets[name]
            if value not in (None, ""):
                return str(value).strip()
    except Exception:
        pass
    return str(os.getenv(name, default) or default).strip()


GITHUB_TOKEN = _secret("GITHUB_TOKEN")
GITHUB_REPO = _secret("GITHUB_REPO")
GITHUB_BRANCH = _secret("GITHUB_BRANCH", "main") or "main"
FINNHUB_API_KEY = _secret("FINNHUB_API_KEY")


# ----------------------------------------------------------------------------- styling
st.markdown(
    """
<style>
html, body, [data-testid="stAppViewContainer"], [data-testid="stSidebar"], .block-container {
    direction: rtl; text-align: right;
}
h1, h2, h3, h4, p, label, .stMarkdown, [data-testid="stMetric"], [data-testid="stCaptionContainer"] {
    direction: rtl; text-align: right;
}
.ltr, .ltr * { direction: ltr; unicode-bidi: embed; text-align: left; display: inline-block; }
table.dash { width: 100%; border-collapse: collapse; direction: rtl; font-size: 0.92rem; }
table.dash th { background: rgba(128,128,128,0.15); padding: 8px 10px; text-align: right; white-space: nowrap; }
table.dash td { padding: 7px 10px; border-bottom: 1px solid rgba(128,128,128,0.2); text-align: right; white-space: nowrap; }
.pos { color: #16a34a; font-weight: 600; }
.neg { color: #dc2626; font-weight: 600; }
.mut { color: #888; }
.badge { padding: 2px 8px; border-radius: 10px; font-size: 0.8rem; font-weight: 600; }
.b-BUILDING { background: #e5e7eb; color: #374151; }
.b-HOLD { background: #dcfce7; color: #166534; }
.b-WATCH { background: #fef3c7; color: #92400e; }
.b-TIGHTEN { background: #fee2e2; color: #991b1b; }
.tablewrap { overflow-x: auto; }
</style>
""",
    unsafe_allow_html=True,
)


# ----------------------------------------------------------------------------- GitHub
def _github_fetch(path: str, token: str, repo: str, branch: str):
    """Returns (parsed_json | None, error_code | None). Error codes are generic; no secrets or URLs."""
    if not token or not repo:
        return None, "missing_config"
    try:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/contents/{path}",
            params={"ref": branch},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.raw+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException:
        return None, "network"
    if r.status_code == 404:
        return None, "not_found"
    if r.status_code in (401, 403):
        return None, "auth"
    if r.status_code != 200:
        return None, f"http_{r.status_code}"
    try:
        return r.json(), None
    except ValueError:
        return None, "bad_json"


@st.cache_data(ttl=60, show_spinner=False)
def load_positions(_token: str, repo: str, branch: str):
    return _github_fetch(POSITIONS_PATH, _token, repo, branch)


@st.cache_data(ttl=60, show_spinner=False)
def load_qqq_state(_token: str, repo: str, branch: str):
    return _github_fetch(QQQ_STATE_PATH, _token, repo, branch)


ERR_TEXT = {
    "missing_config": "חסרה הגדרת GITHUB_TOKEN או GITHUB_REPO ב-Secrets.",
    "not_found": "הקובץ לא נמצא ב-repo (בדוק שם repo, branch והנתיב).",
    "auth": "אין הרשאה ל-repo (בדוק שהטוקן תקף ויש לו הרשאת Contents: Read).",
    "network": "שגיאת רשת בגישה ל-GitHub.",
    "bad_json": "הקובץ ב-repo אינו JSON תקין.",
}


def _positions_list(data) -> list[dict]:
    if isinstance(data, dict):
        data = data.get("positions", [])
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []


# ----------------------------------------------------------------------------- prices
def _num(x):
    try:
        v = float(x)
        return v if v == v and abs(v) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _finnhub_quote(ticker: str, key: str):
    if not key:
        return None
    try:
        r = requests.get(
            "https://finnhub.io/api/v1/quote",
            params={"symbol": ticker},
            headers={"X-Finnhub-Token": key},  # header, not query string -> never appears in a URL/exception
            timeout=HTTP_TIMEOUT,
        )
        if r.status_code != 200:
            return None
        price = _num(r.json().get("c"))
        return price if price and price > 0 else None
    except (requests.RequestException, ValueError):
        return None


def _yf_quote(ticker: str):
    try:
        import yfinance as yf

        t = yf.Ticker(ticker)
        try:
            price = _num(t.fast_info["last_price"])
            if price and price > 0:
                return price
        except Exception:
            pass
        h = t.history(period="1d", interval="1m")
        if h is not None and not h.empty:
            price = _num(h["Close"].dropna().iloc[-1])
            if price and price > 0:
                return price
    except Exception:
        pass
    return None


@st.cache_data(ttl=55, show_spinner=False)
def fetch_prices(tickers: tuple[str, ...], _key: str):
    """{ticker: (price | None, source)}"""
    out = {}
    for tk in tickers:
        p = _finnhub_quote(tk, _key)
        if p:
            out[tk] = (p, "Finnhub")
            continue
        p = _yf_quote(tk)
        out[tk] = (p, "yfinance") if p else (None, "—")
    return out


# ----------------------------------------------------------------------------- formatting helpers
def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def ltr(x) -> str:
    return f'<span class="ltr">{esc(x)}</span>'


def money(x) -> str:
    v = _num(x)
    return ltr(f"${v:,.2f}") if v is not None else '<span class="mut">—</span>'


def pct_cell(x, digits: int = 2) -> str:
    v = _num(x)
    if v is None:
        return '<span class="mut">—</span>'
    cls = "pos" if v > 0 else "neg" if v < 0 else "mut"
    return f'<span class="{cls}">{ltr(f"{v:+.{digits}f}%")}</span>'


def date_cell(x) -> str:
    if not x:
        return '<span class="mut">—</span>'
    try:
        return ltr(pd.Timestamp(x).strftime("%d.%m.%Y"))
    except Exception:
        return ltr(str(x)[:10])


def html_table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="tablewrap"><table class="dash"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def exit_status(p: dict) -> str:
    intel = p.get("exit_intelligence")
    status = str(intel.get("status", "BUILDING")) if isinstance(intel, dict) else "BUILDING"
    return status.upper()


def status_badge(status: str) -> str:
    cls = status if status in ("BUILDING", "HOLD", "TIGHTEN", "WATCH") else "BUILDING"
    return f'<span class="badge b-{cls}">{esc(status)}</span>'


def floor_cell(p: dict, price) -> str:
    floor = _num(p.get("profit_exit_floor"))
    active = bool(p.get("profit_protection_active"))
    if not active or floor is None:
        return '<span class="mut">לא פעיל</span>'
    txt = f"פעיל · {ltr(f'${floor:,.2f}')}"
    if price:
        txt += f' · {ltr(f"{(price - floor) / price * 100:+.1f}%")}'
    return txt


# ----------------------------------------------------------------------------- QQQ macro tier
QQQ_LABEL = {
    "DORMANT": "רדום",
    "ARMED": "דרוך (ירידה ≥10%)",
    "TIER_1": "שלב 1 · חשיפה 30%",
    "TIER_2": "שלב 2 · חשיפה 70%",
    "TIER_3_COMPLETE": "שלב 3 · חשיפה 100%",
    "FAILED": "נכשל · חשיפה 0%",
}


def macro_tier_text() -> tuple[str, str | None]:
    data, err = load_qqq_state(GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH)
    if err or not isinstance(data, dict):
        return "לא זמין", None
    state = str(data.get("state", ""))
    label = QQQ_LABEL.get(state, state or "לא זמין")
    exposure = data.get("exposure_pct")
    note = f"עודכן עד {str(data.get('last_bar_date', ''))[:10]}" if data.get("last_bar_date") else None
    if state == "ARMED" and exposure is None:
        exposure = None
    return label, note


# ----------------------------------------------------------------------------- live section (auto-refresh)
@st.fragment(run_every=REFRESH)
def live_section():
    data, err = load_positions(GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH)
    if err:
        st.error(ERR_TEXT.get(err, f"שגיאה בקריאת נתוני הפוזיציות ({err})."))
        return

    open_pos = [p for p in _positions_list(data) if not p.get("closed", False) and p.get("ticker")]
    prices = fetch_prices(tuple(sorted({str(p["ticker"]).upper() for p in open_pos})), FINNHUB_API_KEY) if open_pos else {}

    rows, pnls, protected = [], [], 0
    for p in sorted(open_pos, key=lambda x: str(x.get("date_open", "")), reverse=True):
        tk = str(p["ticker"]).upper()
        entry = _num(p.get("entry"))
        stop = _num(p.get("stop_initial"))
        price, _src = prices.get(tk, (None, "—"))
        chg = (price - entry) / entry * 100 if price and entry else None
        stop_dist = (price - stop) / price * 100 if price and stop else None
        if chg is not None:
            pnls.append(chg)
        if p.get("profit_protection_active"):
            protected += 1
        rows.append([
            f"<b>{ltr(tk)}</b>",
            esc(p.get("pattern") or "—"),
            date_cell(p.get("date_open")),
            money(entry),
            f"<b>{money(price)}</b>" if price else '<span class="mut">אין מחיר</span>',
            pct_cell(chg),
            pct_cell(stop_dist, 1) if stop_dist is not None else '<span class="mut">—</span>',
            floor_cell(p, price),
            status_badge(exit_status(p)),
        ])

    avg_pnl = sum(pnls) / len(pnls) if pnls else None
    tier, tier_note = macro_tier_text()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("פוזיציות פתוחות", f"{len(open_pos)} / {MAX_POSITIONS}")
    c2.metric("רווח/הפסד לא ממומש (ממוצע)", f"{avg_pnl:+.2f}%" if avg_pnl is not None else "—")
    c3.metric("Profit Protection פעיל", f"{protected}")
    c4.metric("שלב מאקרו (QQQ)", tier, help=tier_note)

    st.subheader("מעקב פוזיציות פתוחות בשידור חי")
    if rows:
        st.markdown(
            html_table(
                ["טיקר", "שם סטאפ", "תאריך פתיחה", "מחיר כניסה", "מחיר חי", "שינוי מהכניסה",
                 "מרחק מ-Stop מקורי", "Profit Floor", "Exit Intelligence"],
                rows,
            ),
            unsafe_allow_html=True,
        )
    else:
        st.info("אין פוזיציות פתוחות כרגע.")

    missing = [str(p["ticker"]).upper() for p in open_pos if not prices.get(str(p["ticker"]).upper(), (None,))[0]]
    note = f"עודכן: {datetime.now(TZ).strftime('%H:%M:%S')} · רענון אוטומטי כל 60 שניות"
    if missing:
        note += f" · חסר מחיר ל: {', '.join(missing)}"
    if not FINNHUB_API_KEY:
        note += " · FINNHUB_API_KEY לא הוגדר, משתמש ב-yfinance"
    st.caption(note)


# ----------------------------------------------------------------------------- closed trades
def closed_trades_section():
    st.subheader("מעקב חודשי: עסקאות שנסגרו")
    data, err = load_positions(GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH)
    if err:
        st.error(ERR_TEXT.get(err, f"שגיאה בקריאת נתוני הפוזיציות ({err})."))
        return

    recs = []
    for p in _positions_list(data):
        if not p.get("closed", False):
            continue
        close_dt = pd.to_datetime(p.get("close_date"), errors="coerce")
        entry = _num(p.get("entry"))
        exit_price = _num(p.get("close_price"))
        result = _num(p.get("pnl_pct"))
        if result is None and entry and exit_price:
            result = (exit_price - entry) / entry * 100
        recs.append({
            "pattern": p.get("pattern") or "—", "ticker": str(p.get("ticker", "")).upper(),
            "entry": entry, "exit": exit_price, "open": p.get("date_open"), "close": close_dt,
            "result": result, "reason": p.get("close_reason") or "—",
        })

    now = datetime.now(TZ)
    current = (now.year, now.month)
    months = {(r["close"].year, r["close"].month) for r in recs if pd.notna(r["close"])} | {current}
    months = sorted(months, reverse=True)

    col_m, col_y, _ = st.columns([1, 1, 3])
    years = sorted({y for y, _ in months}, reverse=True)
    year = col_y.selectbox("שנה", years, index=years.index(current[0]))
    month_opts = sorted({m for y, m in months if y == year} | ({current[1]} if year == current[0] else set()))
    default_m = current[1] if current[1] in month_opts else month_opts[-1]
    month = col_m.selectbox("חודש", month_opts, index=month_opts.index(default_m))

    sel = sorted(
        [r for r in recs if pd.notna(r["close"]) and r["close"].year == year and r["close"].month == month],
        key=lambda r: r["close"], reverse=True,
    )
    results = [r["result"] for r in sel if r["result"] is not None]
    wins = sum(1 for v in results if v > 0)
    win_rate = wins / len(results) * 100 if results else None
    cumulative = 1.0
    for v in results:
        cumulative *= 1 + v / 100
    cumulative_pct = (cumulative - 1) * 100 if results else None

    m1, m2, m3 = st.columns(3)
    m1.metric("סה\"כ עסקאות סגורות החודש", f"{len(sel)}")
    m2.metric("אחוז הצלחה (Win Rate)", f"{win_rate:.0f}%" if win_rate is not None else "—")
    m3.metric("תשואה מצטברת החודש", f"{cumulative_pct:+.2f}%" if cumulative_pct is not None else "—",
              help="ריבית דריבית על תוצאות העסקאות, כל עסקה במשקל שווה")

    if sel:
        rows = [[
            esc(r["pattern"]), f"<b>{ltr(r['ticker'])}</b>", money(r["entry"]), money(r["exit"]),
            date_cell(r["open"]), date_cell(r["close"]), pct_cell(r["result"]), esc(r["reason"]),
        ] for r in sel]
        st.markdown(
            html_table(["שם סטאפ", "טיקר", "מחיר כניסה", "מחיר יציאה", "תאריך פתיחה",
                        "תאריך סגירה", "תוצאה סופית", "סיבת יציאה"], rows),
            unsafe_allow_html=True,
        )
    else:
        st.info("אין עסקאות סגורות בחודש שנבחר.")


# ----------------------------------------------------------------------------- page
st.title("📈 מעקב סווינג חי")
live_section()
st.divider()
closed_trades_section()
