import os
import re
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional, Tuple

import requests

IST = timezone(timedelta(hours=5, minutes=30))
IPOALERTS_BASE = "https://api.ipoalerts.in"
IPOS_MARKETS_BASE = "https://ipos.markets/api/v1/subscription"

# Configurable alert thresholds (can also be overridden via env vars)
MIN_TOTAL_SUB_X = float(os.getenv("MIN_TOTAL_SUB_X", "5.0"))
MIN_QIB_SUB_X = float(os.getenv("MIN_QIB_SUB_X", "2.0"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "55"))
INCLUDE_SME = os.getenv("INCLUDE_SME", "false").lower() == "true"
TEST_MODE = os.getenv("TEST_MODE", "false").lower() == "true"


@dataclass
class IPOItem:
    name: str
    symbol: str
    slug: str
    segment: str               # "MAINBOARD" or "SME"
    start_date: str
    close_date: str
    listing_date: str
    price_low: float
    price_high: float
    lot_size: int
    min_amount: float
    issue_size_cr: float
    issue_size_text: str
    qib_x: float
    nii_x: float
    retail_x: float
    total_x: float
    sub_as_of: str
    gmp_inr: float
    gmp_range_text: str
    allotment_date: str = "T+1 (Check RTA)"
    strengths: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    info_url: str = ""


def parse_price_range(price_range: str) -> Tuple[float, float]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", str(price_range or ""))]
    if not nums:
        return 0.0, 0.0
    return (nums[0], nums[0]) if len(nums) == 1 else (min(nums[0], nums[-1]), max(nums[0], nums[-1]))


def parse_issue_size_cr(issue_size: str) -> float:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", str(issue_size or ""))]
    return nums[0] if nums else 0.0


def normalize_date(date_val: Optional[str]) -> str:
    if not date_val:
        return ""
    return str(date_val).strip()[:10]  # Expects YYYY-MM-DD prefix

def fetch_open_ipos_from_ipoalerts(api_key: str) -> List[Dict[str, Any]]:
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    all_ipos: List[Dict[str, Any]] = []
    page = 1
    max_pages = 5  # Protects the 25 req/day free quota

    while page <= max_pages:
        params: Dict[str, Any] = {"status": "open"}
        if page > 1:
            params["page"] = page

        resp = requests.get(
            f"{IPOALERTS_BASE}/ipos",
            params=params,
            headers=headers,
            timeout=25,
        )

        if not resp.ok:
            print(f"API Error {resp.status_code} for {resp.url}: {resp.text}")
            if page > 1:
                # Keep already-fetched IPOs if pagination is restricted on the free plan
                break
            resp.raise_for_status()

        payload = resp.json()
        batch = payload.get("ipos") or payload.get("data") or []
        all_ipos.extend(batch)

        meta = payload.get("meta") or {}
        total_pages = int(meta.get("totalPages") or meta.get("total_pages") or 1)
        if page >= total_pages or not batch:
            break
        page += 1

    return all_ipos
def fetch_ipo_detail(api_key: str, identifier: str) -> Dict[str, Any]:
    headers = {"x-api-key": api_key, "Content-Type": "application/json"}
    try:
        resp = requests.get(f"{IPOALERTS_BASE}/ipos/{identifier}", headers=headers, timeout=20)
        if resp.ok:
            data = resp.json()
            return data.get("ipo") or data
    except Exception as exc:
        print(f"Warning: detail fetch skipped for {identifier}: {exc}")
    return {}


def fetch_live_subscription(symbol: str, slug: str, name: str) -> Dict[str, Any]:
    """Fetch official consolidated NSE/BSE category subscription from ipos.markets (no API key)."""
    for query in [symbol, slug, name]:
        if not query:
            continue
        try:
            resp = requests.get(IPOS_MARKETS_BASE, params={"symbol": query}, timeout=20)
            if resp.ok:
                data = resp.json()
                if isinstance(data, dict) and (data.get("categories") or data.get("total_times") is not None):
                    return data
        except Exception as exc:
            print(f"Warning: subscription lookup failed for {query}: {exc}")
    return {}


def extract_gmp(ipo_dict: Dict[str, Any]) -> Tuple[float, str]:
    gmp_obj = ipo_dict.get("gmp") or {}
    if isinstance(gmp_obj, (int, float)):
        val = float(gmp_obj)
        return val, f"₹{val:.0f}"

    agg = gmp_obj.get("aggregations") or {}
    median_val = agg.get("median") or agg.get("mean") or agg.get("max") or 0.0
    min_val = agg.get("min")
    max_val = agg.get("max")

    if not median_val and gmp_obj.get("sources"):
        prices = [float(s["gmpPrice"]) for s in gmp_obj["sources"] if s.get("gmpPrice") is not None]
        if prices:
            median_val = sum(prices) / len(prices)
            min_val, max_val = min(prices), max(prices)

    gmp_val = float(median_val or 0.0)
    if min_val is not None and max_val is not None and float(min_val) != float(max_val):
        range_text = f"₹{float(min_val):.0f}–₹{float(max_val):.0f}"
    else:
        range_text = f"₹{gmp_val:.0f}"
    return gmp_val, range_text


def build_closing_day_items(api_key: str, today_str: str) -> List[IPOItem]:
    open_ipos = fetch_open_ipos_from_ipoalerts(api_key)
    items: List[IPOItem] = []

    for raw in open_ipos:
        close_date = normalize_date(raw.get("endDate"))
        if not TEST_MODE and close_date != today_str:
            continue

        raw_type = str(raw.get("type") or "").upper()
        segment = "SME" if "SME" in raw_type else "MAINBOARD"
        if segment == "SME" and not INCLUDE_SME:
            continue

        identifier = raw.get("id") or raw.get("slug") or raw.get("symbol") or ""
        detail = fetch_ipo_detail(api_key, str(identifier)) if identifier else {}
        merged = {**raw, **detail}

        symbol = str(merged.get("symbol") or "").strip()
        slug = str(merged.get("slug") or "").strip()
        name = str(merged.get("name") or symbol or "Unknown IPO").strip()

        sub = fetch_live_subscription(symbol, slug, name)
        cats = sub.get("categories") or {}

        def cat_times(key: str) -> float:
            c = cats.get(key) or {}
            val = c.get("times")
            return float(val) if val is not None else 0.0

        qib_x = cat_times("QIB")
        nii_x = cat_times("NII")
        retail_x = cat_times("RII")
        total_raw = sub.get("total_times")
        if total_raw is None:
            total_raw = sub.get("lower_bound_times")
        total_x = float(total_raw) if total_raw is not None else 0.0

        price_low, price_high = parse_price_range(merged.get("priceRange", ""))
        lot_size = int(merged.get("minQty") or 0)
        min_amount = float(merged.get("minAmount") or (price_high * lot_size))
        issue_size_text = str(merged.get("issueSize") or "N/A")
        issue_size_cr = parse_issue_size_cr(issue_size_text)
        gmp_inr, gmp_range_text = extract_gmp(merged)

        # Pull allotment date from schedule if available
        allotment_date = "T+1 (Check RTA)"
        for ev in merged.get("schedule") or []:
            if "allotment" in str(ev.get("event", "")).lower():
                allotment_date = normalize_date(ev.get("date")) or allotment_date
                break

        items.append(
            IPOItem(
                name=name,
                symbol=symbol or slug.upper(),
                slug=slug,
                segment=segment,
                start_date=normalize_date(merged.get("startDate")),
                close_date=close_date or today_str,
                listing_date=normalize_date(merged.get("listingDate")) or "T+3",
                price_low=price_low,
                price_high=price_high,
                lot_size=lot_size,
                min_amount=min_amount,
                issue_size_cr=issue_size_cr,
                issue_size_text=issue_size_text,
                qib_x=qib_x,
                nii_x=nii_x,
                retail_x=retail_x,
                total_x=total_x,
                sub_as_of=str(sub.get("as_of") or "Live Exchange Book"),
                gmp_inr=gmp_inr,
                gmp_range_text=gmp_range_text,
                allotment_date=allotment_date,
                strengths=[str(s) for s in (merged.get("strengths") or [])[:2]],
                risks=[str(r) for r in (merged.get("risks") or [])[:2]],
                info_url=str(merged.get("infoUrl") or ""),
            )
        )

    return items


def score_listing_gains(ipo: IPOItem) -> Dict[str, Any]:
    gmp_pct = (ipo.gmp_inr / ipo.price_high * 100.0) if ipo.price_high > 0 else 0.0
    score = 0
    drivers: List[str] = []
    flags: List[str] = []

    # 1. QIB Subscription (35 pts — strongest institutional conviction signal)
    if ipo.qib_x >= 25:
        score += 35
        drivers.append(f"Heavy QIB surge ({ipo.qib_x:.1f}x)")
    elif ipo.qib_x >= 10:
        score += 26
        drivers.append(f"Strong QIB demand ({ipo.qib_x:.1f}x)")
    elif ipo.qib_x >= 3:
        score += 15
    else:
        flags.append(f"Low QIB participation ({ipo.qib_x:.1f}x)")

    # 2. Live GMP % (30 pts — strongest empirical predictor of Day-1 pop)
    if gmp_pct >= 30:
        score += 30
        drivers.append(f"High GMP (+{gmp_pct:.1f}%)")
    elif gmp_pct >= 20:
        score += 23
        drivers.append(f"Solid GMP (+{gmp_pct:.1f}%)")
    elif gmp_pct >= 10:
        score += 14
    else:
        flags.append(f"Thin GMP (+{gmp_pct:.1f}%) — low listing cushion")

    # 3. NII / HNI Subscription (20 pts)
    if ipo.nii_x >= 30:
        score += 20
        drivers.append(f"Aggressive NII/HNI bidding ({ipo.nii_x:.1f}x)")
    elif ipo.nii_x >= 15:
        score += 14
    elif ipo.nii_x >= 5:
        score += 7

    # 4. Retail Demand & Issue Size Liquidity (15 pts)
    if ipo.retail_x >= 8:
        score += 8
    elif ipo.retail_x >= 3:
        score += 4
    if ipo.segment == "MAINBOARD" and 200 <= ipo.issue_size_cr <= 3500:
        score += 7
    elif ipo.segment == "MAINBOARD" and ipo.issue_size_cr > 3500:
        score += 3
        flags.append(f"Large issue size ({ipo.issue_size_text}) — heavier Day-1 supply")
    elif ipo.segment == "SME":
        score += 4
        flags.append("SME IPO: larger lot size, lower liquidity & 90% NSE open cap")

    if score >= 75 and ipo.qib_x >= 3.0 and gmp_pct >= 15.0:
        tier = "HIGH"
        verdict = "STRONG APPLY (Apply at Cut-Off / Upper Band)"
    elif score >= 55:
        tier = "MODERATE"
        verdict = "SELECTIVE APPLY (Confirm GMP holds before 4:00 PM)"
    else:
        tier = "LOW / SKIP"
        verdict = "SKIP FOR LISTING GAINS"

    variance = 7.0 if ipo.segment == "MAINBOARD" else 10.0
    band_low = max(0.0, gmp_pct - variance)
    band_high = gmp_pct + variance

    return {
        "score": score,
        "tier": tier,
        "verdict": verdict,
        "gmp_pct": gmp_pct,
        "est_listing": ipo.price_high + ipo.gmp_inr,
        "est_lot_profit": ipo.gmp_inr * ipo.lot_size,
        "gain_band": f"+{band_low:.0f}% to +{band_high:.0f}%",
        "drivers": drivers,
        "flags": flags,
    }


def render_html_email(qualifying: List[Tuple[IPOItem, Dict[str, Any]]], today_str: str) -> str:
    cards: List[str] = []
    for ipo, res in qualifying:
        badge_bg = "#16a34a" if res["tier"] == "HIGH" else ("#d97706" if res["tier"] == "MODERATE" else "#dc2626")
        drivers_txt = " · ".join(res["drivers"]) if res["drivers"] else "Moderate subscription & GMP"
        flags_html = "<br>".join(f"• {f}" for f in res["flags"]) if res["flags"] else "None major"
        risk_notes_html = ""
        if ipo.risks:
            risk_notes_html = f"<div style='margin-top:6px;color:#475569;font-size:12.5px;'><b>DRHP Watchpoints:</b> {' | '.join(ipo.risks)}</div>"

        cards.append(f"""
        <div style="border:1px solid #cbd5e1;border-radius:10px;margin-bottom:22px;overflow:hidden;font-family:Arial,Helvetica,sans-serif;">
          <!-- TOP: IPO NAME -->
          <div style="background:#0f172a;color:#ffffff;padding:16px 20px;">
            <div style="font-size:20px;font-weight:700;">
              {ipo.name}
              <span style="font-size:11px;background:#334155;padding:3px 8px;border-radius:4px;margin-left:8px;vertical-align:middle;">{ipo.segment}</span>
            </div>
            <div style="font-size:12px;color:#cbd5e1;margin-top:5px;">
              Symbol: <b>{ipo.symbol}</b> &nbsp;|&nbsp; Closing Date: <b>{ipo.close_date}</b> &nbsp;|&nbsp; Broker Cutoff: ~4:00 PM IST &nbsp;|&nbsp; UPI Mandate: 5:00 PM IST
            </div>
          </div>

          <!-- MIDDLE: ESSENTIAL DETAILS -->
          <div style="padding:16px 20px;background:#ffffff;color:#0f172a;font-size:13.5px;line-height:1.65;">
            <table style="width:100%;border-collapse:collapse;">
              <tr>
                <td style="padding:5px 0;color:#475569;width:36%;"><b>Price Band (Bid Cut-Off)</b></td>
                <td><b>₹{ipo.price_low:,.0f} – ₹{ipo.price_high:,.0f}</b></td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>Lot Size &amp; 1-Lot Amount</b></td>
                <td>{ipo.lot_size} shares = <b>₹{ipo.min_amount:,.0f}</b> (Retail 1 Lot)</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>Live Subscription</b></td>
                <td><b>QIB: {ipo.qib_x:.2f}x</b> &nbsp;|&nbsp; <b>NII: {ipo.nii_x:.2f}x</b> &nbsp;|&nbsp; Retail: {ipo.retail_x:.2f}x &nbsp;|&nbsp; <b>Total: {ipo.total_x:.2f}x</b></td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>Live GMP &amp; Est. Listing</b></td>
                <td><b>+₹{ipo.gmp_inr:,.0f} (+{res['gmp_pct']:.1f}%)</b> [Range: {ipo.gmp_range_text}] → Est. <b>₹{res['est_listing']:,.0f}</b> (~₹{res['est_lot_profit']:,.0f} gross/lot)</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>Issue Size</b></td>
                <td>{ipo.issue_size_text}</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>T+3 Schedule</b></td>
                <td>Open: {ipo.start_date} · Close: {ipo.close_date} · Allotment: {ipo.allotment_date} · <b>Listing: {ipo.listing_date}</b></td>
              </tr>
            </table>
            {risk_notes_html}
          </div>

          <!-- END: LISTING GAINS PROBABILITY -->
          <div style="padding:15px 20px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:13.5px;">
            <div style="font-size:15px;font-weight:700;color:{badge_bg};">
              LISTING GAINS PROBABILITY: {res['tier']} ({res['score']} / 100) &nbsp;|&nbsp; Expected Gain: {res['gain_band']}
            </div>
            <div style="margin-top:6px;color:#0f172a;"><b>Action Verdict:</b> {res['verdict']}</div>
            <div style="margin-top:4px;color:#334155;"><b>Key Drivers:</b> {drivers_txt}</div>
            <div style="margin-top:4px;color:#b91c1c;"><b>Caution / Flags:</b><br>{flags_html}</div>
          </div>
        </div>
        """)

    test_banner = (
        "<div style='background:#fef3c7;border:1px solid #f59e0b;padding:10px 14px;border-radius:6px;margin-bottom:16px;font-family:Arial,sans-serif;font-size:13px;'>"
        "<b>TEST MODE ACTIVE:</b> Showing sample/open IPO cards regardless of close date and minimum thresholds.</div>"
        if TEST_MODE
        else ""
    )
    return (
        f"<html><body style='max-width:680px;margin:0 auto;padding:12px;'>"
        f"{test_banner}"
        f"<h2 style='font-family:Arial,sans-serif;color:#0f172a;'>Closing-Day High-Subscription IPO Alert — {today_str}</h2>"
        f"{''.join(cards)}"
        f"<p style='font-family:Arial,sans-serif;font-size:11.5px;color:#64748b;'>"
        f"Listing-day tip: Check NSE 09:00–09:45 AM pre-open equilibrium on Listing Day (T+3) and execute your same-day exit plan at 10:00 AM IST. "
        f"Automated data from ipoalerts.in &amp; ipos.markets; verify final UPI mandate &amp; live subscription before 4:00 PM IST.</p>"
        f"</body></html>"
    )


def send_email(subject: str, html_body: str) -> None:
    sender = os.environ.get("GMAIL_SENDER", "").strip()
    app_password = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    recipient = os.environ.get("GMAIL_RECIPIENT", "").strip()

    if not sender or "@" not in sender:
        raise ValueError(f"GMAIL_SENDER secret is missing or invalid (len={len(sender)}). Check GitHub Repository Secrets.")
    if len(app_password) != 16:
        raise ValueError(f"GMAIL_APP_PASSWORD length is {len(app_password)} (expected 16-char Gmail App Password). Check GitHub Repository Secrets.")
    if not recipient or "@" not in recipient:
        raise ValueError(f"GMAIL_RECIPIENT secret is missing or invalid (len={len(recipient)}). Check GitHub Repository Secrets.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(sender, app_password)
            server.sendmail(sender, recipient, msg.as_string())
    except smtplib.SMTPAuthenticationError as exc:
        print(f"Gmail AUTH failed ({exc.smtp_code}): {exc.smtp_error}")
        raise
        
def main() -> None:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    api_key = os.environ["IPOALERTS_API_KEY"]

    items = build_closing_day_items(api_key, today_str)
    qualifying: List[Tuple[IPOItem, Dict[str, Any]]] = []

    for ipo in items:
        res = score_listing_gains(ipo)
        if TEST_MODE or (ipo.total_x >= MIN_TOTAL_SUB_X and ipo.qib_x >= MIN_QIB_SUB_X and res["score"] >= MIN_SCORE):
            qualifying.append((ipo, res))

    # Fallback mock card ONLY when TEST_MODE=true and no IPO is open today
    if TEST_MODE and not qualifying:
        sample = IPOItem(
            name="SAMPLE MAINBOARD TECH LTD (TEST EMAIL)",
            symbol="SAMPLEIPO",
            slug="sample-mainboard-tech",
            segment="MAINBOARD",
            start_date=today_str,
            close_date=today_str,
            listing_date="T+3",
            price_low=400,
            price_high=420,
            lot_size=35,
            min_amount=14700,
            issue_size_cr=950,
            issue_size_text="₹950 Cr",
            qib_x=38.4,
            nii_x=46.2,
            retail_x=14.5,
            total_x=29.8,
            sub_as_of="Test Snapshot",
            gmp_inr=115,
            gmp_range_text="₹110–₹120",
        )
        qualifying.append((sample, score_listing_gains(sample)))

    qualifying.sort(key=lambda pair: pair[1]["score"], reverse=True)

    if not qualifying:
        print(f"[{today_str}] No high-subscription closing-day IPOs found (Thresholds: Total>={MIN_TOTAL_SUB_X}x, QIB>={MIN_QIB_SUB_X}x, Score>={MIN_SCORE}). No email sent.")
        return

    tag = "[TEST] " if TEST_MODE else ""
    subject = f"{tag}[IPO CLOSING TODAY] {len(qualifying)} Listing-Gain Alert(s) — {today_str}"
    send_email(subject, render_html_email(qualifying, today_str))
    print(f"[{today_str}] Email sent with {len(qualifying)} IPO(s).")


if __name__ == "__main__":
    main()
