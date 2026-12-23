import datetime as dt
import os
import re
import smtplib
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Tuple

import markdown as md_lib
import pandas as pd
import requests
import yfinance as yf
from google import genai

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# Curated high-liquidity NSE F&O universe (filtered dynamically to ₹300–₹3,000, NATR >= 1.5%, >= ₹50 Cr turnover)
NSE_FO_UNIVERSE = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK", "INDUSINDBK", "AUBANK",
    "BAJFINANCE", "BAJAJFINSV", "SHRIRAMFIN", "CHOLAFIN", "JIOFIN", "MUTHOOTFIN", "PFC", "RECLTD",
    "SBILIFE", "HDFCLIFE", "ICICIPRULI", "ICICIGI", "INFY", "TCS", "HCLTECH", "TECHM", "WIPRO",
    "LTIM", "MPHASIS", "COFORGE", "PERSISTENT", "KPITTECH", "TATAMOTORS", "M&M", "HEROMOTOCO",
    "EICHERMOT", "TVSMOTOR", "BHARATFORG", "MOTHERSON", "ASHOKLEY", "EXIDEIND", "SONACOMS",
    "SUNPHARMA", "CIPLA", "DRREDDY", "LUPIN", "AUROPHARMA", "DIVISLAB", "BIOCON", "GLENMARK",
    "LAURUSLABS", "ZYDUSLIFE", "ALKEM", "TORNTPHARM", "MAXHEALTH", "APOLLOHOSP",
    "TATASTEEL", "HINDALCO", "JSWSTEEL", "JINDALSTEL", "VEDL", "NMDC", "NATIONALUM", "COALINDIA",
    "LT", "SIEMENS", "CUMMINSIND", "BHEL", "HAL", "BEL", "MAZDOCK", "BDL", "CGPOWER", "POLYCAB",
    "HAVELLS", "VOLTAS", "DIXON", "ABB", "KEI", "ASTRAL",
    "BHARTIARTL", "INDIGO", "ADANIENT", "ADANIPORTS", "ADANIGREEN", "ADANIPOWER", "TATAPOWER",
    "NTPC", "POWERGRID", "ONGC", "BPCL", "HINDPETRO", "IOC", "GAIL", "IGL", "PETRONET",
    "ITC", "HINDUNILVR", "TATACONSUM", "DABUR", "GODREJCP", "MARICO", "COLPAL", "BRITANNIA",
    "VBL", "UNITDSPR", "TRENT", "TITAN", "DMART", "ZOMATO", "ETERNAL", "NAUKRI", "PAYTM",
    "DLF", "GODREJPROP", "OBEROIRLTY", "LODHA", "PRESTIGE", "PHOENIXLTD",
    "ASIANPAINT", "BERGEPAINT", "PIDILITIND", "SRF", "PIIND", "UPL", "DEEPAKNTR", "TATACHEM",
    "ULTRACEMCO", "GRASIM", "AMBUJACEM", "ACC", "DALBHARAT", "JUBLFOOD", "INDHOTEL", "IRCTC",
    "MCX", "BSE", "CDSL", "ANGELONE", "CAMS", "KFINTECH",
]

MACRO_TICKERS = {
    "NIFTY_50": "^NSEI",
    "INDIA_VIX": "^INDIAVIX",
    "SP500": "^GSPC",
    "NASDAQ": "^IXIC",
    "DOW": "^DJI",
    "NIKKEI": "^N225",
    "HANG_SENG": "^HSI",
    "DAX": "^GDAXI",
    "CRUDE_WTI": "CL=F",
    "USD_INR": "INR=X",
}

SECTOR_TICKERS = {
    "Nifty Bank": "^NSEBANK",
    "Nifty IT": "^CNXIT",
    "Nifty Pharma": "^CNXPHARMA",
    "Nifty Auto": "^CNXAUTO",
    "Nifty Metal": "^CNXMETAL",
    "Nifty FMCG": "^CNXFMCG",
    "Nifty Realty": "^CNXREALTY",
    "Nifty Energy": "^CNXENERGY",
    "Nifty Infra": "^CNXINFRA",
    "Nifty Financial": "^CNXFIN",
}

NEWS_FEEDS = [
    ("ET Markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("ET Stocks", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ("LiveMint Markets", "https://www.livemint.com/rss/markets"),
    ("Moneycontrol Buzzing", "https://www.moneycontrol.com/rss/buzzingstocks.xml"),
    ("Google News Pre-Market", "https://news.google.com/rss/search?q=GIFT+Nifty+OR+%22FII+DII%22+OR+%22stocks+to+watch%22+India+NSE+when:1d&hl=en-IN&gl=IN&ceid=IN:en"),
    ("Google News Brokerage", "https://news.google.com/rss/search?q=NSE+stock+brokerage+upgrade+OR+downgrade+OR+earnings+OR+%22order+win%22+when:1d&hl=en-IN&gl=IN&ceid=IN:en"),
]


def safe_float(val: Any) -> float:
    try:
        f = float(val)
        return 0.0 if pd.isna(f) else f
    except Exception:
        return 0.0


def calc_ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def calc_natr14(df: pd.DataFrame) -> float:
    high = df["High"]
    low = df["Low"]
    close = df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(14).mean().iloc[-1]
    last_close = safe_float(close.iloc[-1])
    if last_close <= 0 or pd.isna(atr14):
        return 0.0
    return round((float(atr14) / last_close) * 100.0, 2)


def fetch_macro_and_sectors() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    all_symbols = list(MACRO_TICKERS.values()) + list(SECTOR_TICKERS.values())
    data = yf.download(
        all_symbols,
        period="4mo",
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        threads=True,
        progress=False,
    )

    macro_summary: Dict[str, Any] = {}
    for name, ticker in MACRO_TICKERS.items():
        try:
            df = data[ticker].dropna(subset=["Close"])
            if len(df) < 2:
                continue
            last_c = safe_float(df["Close"].iloc[-1])
            prev_c = safe_float(df["Close"].iloc[-2])
            pct_1d = round(((last_c - prev_c) / prev_c) * 100.0, 2) if prev_c else 0.0
            entry: Dict[str, Any] = {
                "close": round(last_c, 2),
                "pct_1d": pct_1d,
                "date": str(df.index[-1].date()),
            }
            if name == "NIFTY_50" and len(df) >= 50:
                ema20 = safe_float(calc_ema(df["Close"], 20).iloc[-1])
                ema50 = safe_float(calc_ema(df["Close"], 50).iloc[-1])
                entry["ema20"] = round(ema20, 2)
                entry["ema50"] = round(ema50, 2)
                entry["macro_regime"] = "BULL (Daily > 50 EMA)" if last_c > ema50 else "BEAR (Daily <= 50 EMA)"
            macro_summary[name] = entry
        except Exception:
            continue

    sectors: List[Dict[str, Any]] = []
    for name, ticker in SECTOR_TICKERS.items():
        try:
            df = data[ticker].dropna(subset=["Close"])
            if len(df) < 6:
                continue
            c0 = safe_float(df["Close"].iloc[-1])
            c1 = safe_float(df["Close"].iloc[-2])
            c5 = safe_float(df["Close"].iloc[-6])
            pct_1d = round(((c0 - c1) / c1) * 100.0, 2) if c1 else 0.0
            pct_5d = round(((c0 - c5) / c5) * 100.0, 2) if c5 else 0.0
            ema50 = safe_float(calc_ema(df["Close"], 50).iloc[-1]) if len(df) >= 50 else 0.0
            sectors.append({
                "sector": name,
                "close": round(c0, 2),
                "pct_1d": pct_1d,
                "pct_5d": pct_5d,
                "vs_50ema": "ABOVE" if (ema50 and c0 > ema50) else "BELOW",
            })
        except Exception:
            continue

    sectors.sort(key=lambda x: (x["pct_1d"], x["pct_5d"]), reverse=True)
    return macro_summary, sectors


def fetch_rss_headlines() -> List[Dict[str, str]]:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; PreMarketWatchlistBot/1.0)"}
    seen_titles = set()
    items: List[Dict[str, str]] = []

    for source_name, url in NEWS_FEEDS:
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if not resp.ok:
                continue
            root = ET.fromstring(resp.content)
            count = 0
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                desc = (item.findtext("description") or "").strip()
                desc = re.sub(r"<[^>]+>", " ", desc)
                desc = re.sub(r"\s+", " ", desc).strip()[:180]
                norm = re.sub(r"\W+", "", title.lower())
                if not title or norm in seen_titles:
                    continue
                seen_titles.add(norm)
                items.append({
                    "source": source_name,
                    "title": title,
                    "pubDate": pub,
                    "snippet": desc,
                })
                count += 1
                if count >= 14:
                    break
        except Exception as exc:
            print(f"RSS fetch warning ({source_name}): {exc}")
            continue

    return items


def screen_nse_stocks(headlines: List[Dict[str, str]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    unique_syms = sorted(set(NSE_FO_UNIVERSE))
    yf_tickers = [f"{s}.NS" for s in unique_syms]
    data = yf.download(
        yf_tickers,
        period="4mo",
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        threads=True,
        progress=False,
    )

    headline_blob = [f"{h['title']} {h['snippet']}".upper() for h in headlines]

    longs: List[Dict[str, Any]] = []
    shorts: List[Dict[str, Any]] = []
    advancers = 0
    decliners = 0
    above_50ema_count = 0
    total_valid = 0

    for sym in unique_syms:
        ticker = f"{sym}.NS"
        try:
            df = data[ticker].dropna(subset=["Close", "High", "Low", "Volume"])
            if len(df) < 55:
                continue

            close = safe_float(df["Close"].iloc[-1])
            prev_close = safe_float(df["Close"].iloc[-2])
            if close <= 0 or prev_close <= 0:
                continue

            total_valid += 1
            pct_1d = round(((close - prev_close) / prev_close) * 100.0, 2)
            if pct_1d > 0:
                advancers += 1
            elif pct_1d < 0:
                decliners += 1

            ema50 = safe_float(calc_ema(df["Close"], 50).iloc[-1])
            if close > ema50:
                above_50ema_count += 1

            # Hard CMP Filter: ₹300 to ₹3,000
            if not (300.0 <= close <= 3000.0):
                continue

            # Exclude extreme circuit-like / exhausted single-day spikes
            if abs(pct_1d) > 11.5:
                continue

            # Hard NATR >= 1.50%
            natr14 = calc_natr14(df)
            if natr14 < 1.50:
                continue

            # Liquidity & Volume Surge vs 10-day average
            last_vol = safe_float(df["Volume"].iloc[-1])
            avg_vol_10d = safe_float(df["Volume"].iloc[-11:-1].mean())
            if avg_vol_10d <= 0:
                continue
            rvol_10d = round(last_vol / avg_vol_10d, 2)
            turnover_cr = round((close * last_vol) / 1e7, 1)
            avg_turnover_cr = round((close * avg_vol_10d) / 1e7, 1)
            if max(turnover_cr, avg_turnover_cr) < 50.0:
                continue

            pdh = round(safe_float(df["High"].iloc[-1]), 2)
            pdl = round(safe_float(df["Low"].iloc[-1]), 2)
            ema20 = safe_float(calc_ema(df["Close"], 20).iloc[-1])
            dist_ema50_pct = round(((close - ema50) / ema50) * 100.0, 2)
            pct_5d = round(((close - safe_float(df["Close"].iloc[-6])) / safe_float(df["Close"].iloc[-6])) * 100.0, 2)

            # Match symbol mentions in overnight RSS headlines
            matched_news = [
                h["title"]
                for h, blob in zip(headlines, headline_blob)
                if re.search(rf"\b{re.escape(sym)}\b", blob)
            ][:3]

            # Deterministic quantitative pre-score (used to hand Gemini the best ~30 candidates)
            natr_pts = 10.0 if 1.8 <= natr14 <= 3.5 else (6.0 if 1.5 <= natr14 <= 4.5 else 3.0)
            vol_pts = min(20.0, rvol_10d * 10.0)
            news_bonus = 12.0 if matched_news else 0.0
            ext_penalty = 6.0 if abs(dist_ema50_pct) > 10.0 else 0.0

            row = {
                "symbol": sym,
                "close": round(close, 2),
                "pct_1d": pct_1d,
                "pct_5d": pct_5d,
                "ema20": round(ema20, 2),
                "ema50": round(ema50, 2),
                "dist_ema50_pct": dist_ema50_pct,
                "natr14": natr14,
                "rvol_10d": rvol_10d,
                "turnover_cr": turnover_cr,
                "pdh": pdh,
                "pdl": pdl,
                "matched_headlines": matched_news,
            }

            if close > ema50:
                trend_pts = 18.0 if close > ema20 and pct_1d >= 0 else 10.0
                row["quant_prescore"] = round(natr_pts + vol_pts + trend_pts + news_bonus - ext_penalty, 1)
                longs.append(row)
            else:
                trend_pts = 18.0 if close < ema20 and pct_1d <= 0 else 10.0
                row["quant_prescore"] = round(natr_pts + vol_pts + trend_pts + news_bonus - ext_penalty, 1)
                shorts.append(row)
        except Exception:
            continue

    longs.sort(key=lambda x: (len(x["matched_headlines"]) > 0, x["quant_prescore"]), reverse=True)
    shorts.sort(key=lambda x: (len(x["matched_headlines"]) > 0, x["quant_prescore"]), reverse=True)

    breadth = {
        "universe_checked": total_valid,
        "advancers": advancers,
        "decliners": decliners,
        "ad_ratio": round(advancers / max(decliners, 1), 2),
        "pct_above_50ema": round((above_50ema_count / max(total_valid, 1)) * 100.0, 1),
    }
    return longs[:18], shorts[:18], breadth


def format_quant_table(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "None qualified."
    lines = ["Symbol | Close(₹) | 1D% | 5D% | 50EMA(₹) | Dist50EMA% | NATR14% | 10D_RVOL | Turnover(Cr) | PDH | PDL | Overnight Headlines"]
    for r in rows:
        news_txt = " ; ".join(r["matched_headlines"]) if r["matched_headlines"] else "None directly matched"
        lines.append(
            f"{r['symbol']} | {r['close']} | {r['pct_1d']}% | {r['pct_5d']}% | {r['ema50']} | "
            f"{r['dist_ema50_pct']}% | {r['natr14']}% | {r['rvol_10d']}x | {r['turnover_cr']} | "
            f"{r['pdh']} | {r['pdl']} | {news_txt}"
        )
    return "\n".join(lines)


def generate_brief_with_gemini(
    today_label: str,
    macro: Dict[str, Any],
    sectors: List[Dict[str, Any]],
    breadth: Dict[str, Any],
    headlines: List[Dict[str, str]],
    long_candidates: List[Dict[str, Any]],
    short_candidates: List[Dict[str, Any]],
) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("GEMINI_API_KEY secret is missing. Add it in GitHub Repository Secrets.")

    headlines_text = "\n".join(
        f"- [{h['source']}] {h['title']}" + (f" ({h['snippet']})" if h["snippet"] else "")
        for h in headlines[:55]
    )
    sector_text = "\n".join(
        f"- {s['sector']}: Close {s['close']} | 1D {s['pct_1d']}% | 5D {s['pct_5d']}% | {s['vs_50ema']} 50 EMA"
        for s in sectors
    )

    prompt = f"""
Act as an expert Indian stock market quantitative analyst and institutional equity intraday trading specialist.
Today's session date: {today_label} (Pre-Market Brief for post-09:30 AM IST stock selection; primary entry window 09:45–14:00 IST; hard MIS square-off 15:15 IST).
I do NOT trade indices; I only trade individual NSE F&O stocks.

CRITICAL DATA INTEGRITY RULES:
1. You MUST pick your **Top 10 Ranked Stocks** STRICTLY from the VERIFIED LONG CANDIDATES (for Long picks) and VERIFIED SHORT CANDIDATES (for Short picks) tables below—every stock there has ALREADY been verified for CMP ₹300–₹3,000, Daily 14-day NATR >= 1.50%, Daily 50 EMA alignment, and high F&O liquidity.
2. NEVER invent stock prices, FII/DII figures, or catalysts not present in the verified data/headlines below. If FII/DII or GIFT Nifty exact numbers are missing from the headlines below, explicitly write "Not reported in overnight feeds — verify before 09:15 open" instead of guessing.
3. Classify every pick as `MACRO` (aligned with NIFTY 50 Daily vs 50 EMA) or `TACTICAL` (counter to NIFTY 50 Daily 50 EMA — only tradable if NIFTY 15m confirms direction vs 15m 20 EMA after 09:45 IST).

### VERIFIED MACRO & GLOBAL SNAPSHOT
{macro}

### VERIFIED F&O UNIVERSE BREADTH (PREV SESSION)
{breadth}

### VERIFIED NSE SECTORAL HEATMAP (SORTED STRONGEST TO WEAKEST)
{sector_text}

### VERIFIED OVERNIGHT INDIAN MARKET & CORPORATE HEADLINES
{headlines_text}

### VERIFIED LONG CANDIDATES (ALL: ₹300–₹3,000 | NATR >= 1.50% | Close > Daily 50 EMA)
{format_quant_table(long_candidates)}

### VERIFIED SHORT CANDIDATES (ALL: ₹300–₹3,000 | NATR >= 1.50% | Close < Daily 50 EMA)
{format_quant_table(short_candidates)}

---
### 100-POINT PROBABILITY RANKING SYSTEM (MUST APPLY TO EVERY PICK)
- **Catalyst & News Quality (0–30 pts):** Tier-1 fresh news/brokerage/earnings/order win = 25–30; sector tailwind/minor positive/negative news = 15–24; pure technical/volume momentum = 8–14.
- **Daily Trend & 50 EMA Structure (0–25 pts):** Clean trend near PDH/PDL without extreme >8% extension from 50 EMA = 20–25; valid side of 50 EMA = 12–19.
- **Institutional Volume Surge (0–20 pts):** 10D RVOL >= 1.8x = 17–20; 1.2x–1.79x = 11–16; <1.2x with strong catalyst = 5–10.
- **Macro & Sectoral Alignment (0–15 pts):** Aligned with NIFTY Daily 50 EMA + Leading/Lagging Sector = 13–15; Tactical counter-macro with strong sector divergence = 7–12.
- **Intraday Tradability / NATR Sweet Spot (0–10 pts):** NATR 1.8%–3.5% = 8–10; 1.5%–1.79% or >3.5% = 4–7.

Select the **Top 10 highest-probability stocks overall**, blending Longs and Shorts proportionally to today's NIFTY regime & breadth, and sort them strictly from **Rank #1 (Highest Probability) down to Rank #10**.

Output in clean Markdown following this EXACT structure:

## ⚡ KITE WATCHLIST QUICK-ADD (RANKED #1 TO #10)
| Rank | NSE Symbol | Direction | Regime | Score (/100) | Ref Price (₹) | NATR % | 10D RVOL | Key Trigger (PDH/PDL) | Skill to Run |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |

*(Also include a single comma-separated line right below the table: `Top 10 Symbols: SYM1, SYM2, ...`)*

---

## PART 1: MARKET REGIME & OVERNIGHT NEWS BRIEF

### 📊 Stock Trading Environment: [Strong Long Momentum / Strong Short Momentum / Stock-Specific Sideways / High-Risk Choppy]
- **The Rationale:** Connect NIFTY 50 vs 50 EMA, F&O breadth, global cues, FII/DII (from headlines if present), and India VIX.

### 📰 Essential Overnight News Summary
*(5–7 crisp bullets summarizing the exact market-moving overnight headlines, FII/DII flows if reported, macro cues, and corporate catalysts.)*

### 🗺️ Sectoral Heatmap & Money Flow
- **Leading Sectors (Bullish Tailwinds):** Top 2 sectors with 1D/5D % and rationale.
- **Lagging Sectors (Bearish Headwinds):** Bottom 2 sectors with 1D/5D % and rationale.

### 💡 Post-9:30 AM Tactical Playbook
- **Preferred Stock Types & Execution Style:** Specific guidance for `09:45–14:00 IST` (ORB vs VWAP pullback vs Tactical confirmation via NIFTY 15m 20 EMA).
- **Volatility & Risk Rule:** Exact guidance based on today's India VIX (`0.75%–1.50%` 15m structural stop, `₹375–₹500` 1R risk, `>= 1.5x` closed 5m local volume, max 2 trades/day).

---

## PART 2: TOP 10 RANKED INTRADAY WATCHLIST (#1 TO #10)
*(List every stock from #1 down to #10 with exact numbers from the tables above)*

### #1. [SYMBOL] — [LONG 🟢 / SHORT 🔴] | Score: [XX]/100 | [MACRO / TACTICAL]
- **Quant Snapshot:** Ref `₹[Close]` | `50 EMA`: `₹[EMA50]` (`[Dist]%`) | `NATR(14)`: `[X.X]%` | `10D RVOL`: `[X.X]x` | `PDH ₹[X]` / `PDL ₹[X]`
- **Score Breakdown:** Catalyst `[X]/30` | Trend `[X]/25` | Volume `[X]/20` | Sector `[X]/15` | Tradability `[X]/10`
- **Catalyst & News:** Specific overnight driver or technical/volume rationale.
- **Post-9:30 AM Plan:** Exact level to watch after `09:45 IST` and invalidation (e.g., avoid chasing if opening gap > 2.5%).
"""

    import time

    client = genai.Client(api_key=api_key)
    preferred_models = [
        os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip(),
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.6-flash",
        "gemini-2.5-flash",
    ]
    models_to_try = list(dict.fromkeys(m for m in preferred_models if m))

    last_err: Exception | None = None
    for attempt in range(1, 4):
        for model_name in models_to_try:
            try:
                print(f"Attempt {attempt}/3 - Calling Gemini model: {model_name}")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                if response.text:
                    return response.text
            except Exception as exc:
                print(f"Model {model_name} failed: {exc}")
                last_err = exc
        if attempt < 3:
            wait_sec = 20 * attempt
            print(f"Temporary API spike; retrying in {wait_sec}s...")
            time.sleep(wait_sec)

    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")

def render_html_email(md_content: str, today_label: str) -> str:
    body_html = md_lib.markdown(
        md_content,
        extensions=["tables", "fenced_code", "nl2br"],
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; color: #1f2937; background: #f8fafc; margin: 0; padding: 16px; line-height: 1.5; }}
  .container {{ max-width: 820px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 24px; }}
  .header {{ border-bottom: 2px solid #0f172a; padding-bottom: 12px; margin-bottom: 18px; }}
  .header h1 {{ margin: 0; font-size: 20px; color: #0f172a; }}
  .header p {{ margin: 4px 0 0; font-size: 13px; color: #475569; }}
  h2 {{ color: #0f172a; font-size: 17px; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; margin-top: 24px; }}
  h3 {{ color: #1e293b; font-size: 15px; margin-top: 18px; margin-bottom: 6px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; margin: 12px 0; }}
  th {{ background: #0f172a; color: #ffffff; text-align: left; padding: 8px 6px; }}
  td {{ border-bottom: 1px solid #e2e8f0; padding: 7px 6px; }}
  tr:nth-child(even) td {{ background: #f8fafc; }}
  code {{ background: #f1f5f9; padding: 2px 5px; border-radius: 4px; font-size: 12px; color: #0f172a; }}
  ul {{ padding-left: 20px; }}
  li {{ margin-bottom: 5px; }}
  .footer {{ margin-top: 24px; padding-top: 12px; border-top: 1px solid #e2e8f0; font-size: 11px; color: #64748b; }}
</style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>NSE Pre-Market Top-10 Intraday Watchlist</h1>
      <p>{today_label} &bull; Screened for ₹300–₹3,000 | NATR ≥ 1.50% | Daily 50 EMA Aligned | Post-9:30 AM Prep</p>
    </div>
    {body_html}
    <div class="footer">
      Automated pre-market briefing generated via GitHub Actions + yfinance + RSS + Gemini. Always verify live opening gap, F&amp;O ban list, and closed 5m trigger volume after 09:45 IST using /chart-analysis-long or /chart-analysis-short before entering.
    </div>
  </div>
</body>
</html>"""


def send_email(subject: str, html_body: str) -> None:
    sender = os.environ.get("GMAIL_SENDER", "").strip()
    app_password = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    recipient = os.environ.get("GMAIL_RECIPIENT", "").strip()

    if not sender or "@" not in sender:
        raise ValueError(f"GMAIL_SENDER secret missing/invalid (len={len(sender)}).")
    if len(app_password) != 16:
        raise ValueError(f"GMAIL_APP_PASSWORD length is {len(app_password)} (expected 16).")
    if not recipient or "@" not in recipient:
        raise ValueError(f"GMAIL_RECIPIENT secret missing/invalid (len={len(recipient)}).")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(sender, app_password)
        server.sendmail(sender, recipient, msg.as_string())


def main() -> None:
    now_ist = dt.datetime.now(IST)
    today_label = now_ist.strftime("%A, %d %b %Y (%H:%M IST)")
    print(f"Starting Pre-Market Top-10 Watchlist generation: {today_label}")

    macro, sectors = fetch_macro_and_sectors()
    headlines = fetch_rss_headlines()
    longs, shorts, breadth = screen_nse_stocks(headlines)
    print(f"Macro keys: {len(macro)} | Sectors: {len(sectors)} | Headlines: {len(headlines)} | Longs: {len(longs)} | Shorts: {len(shorts)}")

    md_report = generate_brief_with_gemini(
        today_label=today_label,
        macro=macro,
        sectors=sectors,
        breadth=breadth,
        headlines=headlines,
        long_candidates=longs,
        short_candidates=shorts,
    )

    nifty_regime = macro.get("NIFTY_50", {}).get("macro_regime", "NSE Pre-Market")
    vix_val = macro.get("INDIA_VIX", {}).get("close", "N/A")
    subject = f"NSE Top-10 Intraday Watchlist ({now_ist.strftime('%d %b')}) | {nifty_regime} | VIX {vix_val}"
    html_body = render_html_email(md_report, today_label)

    send_email(subject, html_body)
    print("Pre-Market Top-10 Watchlist email sent successfully!")


if __name__ == "__main__":
    main()
