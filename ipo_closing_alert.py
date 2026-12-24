import html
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
    allotment_date: str = "T+1 (Check RTA)"
    strengths: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    info_url: str = ""


def to_float(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^\d.-]", "", str(val).replace(",", ""))
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def parse_price_range(price_range: str) -> Tuple[float, float]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", str(price_range or ""))]
    if not nums:
        return 0.0, 0.0
    return (nums[0], nums[0]) if len(nums) == 1 else (min(nums[0], nums[-1]), max(nums[0], nums[-1]))


def parse_issue_size_cr(issue_size: str) -> float:
    text = str(issue_size or "")
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", text)]
    if not nums:
        return 0.0
    low = text.lower()
    if "lakh" in low or "lac" in low:
        return nums[0] / 100.0
    return nums[0]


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


def build_closing_day_items(api_key: str, today_str: str) -> List[IPOItem]:
    open_ipos = fetch_open_ipos_from_ipoalerts(api_key)
    print(f"[{today_str}] Fetched {len(open_ipos)} open IPO(s) from ipoalerts.in.")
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
        if not sub:
            print(f"Warning: No subscription data returned from ipos.markets for '{symbol or slug or name}'.")
        cats = sub.get("categories") or {}

        def cat_times(key: str) -> float:
            c = cats.get(key) or cats.get(key.lower()) or {}
            return to_float(c.get("times"))

        qib_x = cat_times("QIB")
        nii_x = cat_times("NII")
        retail_x = cat_times("RII")
        total_raw = sub.get("total_times")
        if total_raw is None:
            total_raw = sub.get("lower_bound_times")
        total_x = to_float(total_raw)
        sub_as_of = str(sub.get("as_of") or ("Unavailable — verify on NSE/BSE" if not sub else "Live Exchange Book"))

        print(
            f"[{today_str}] {symbol or slug.upper()} ({segment}) | "
            f"QIB={qib_x:.2f}x NII={nii_x:.2f}x RII={retail_x:.2f}x Total={total_x:.2f}x | as_of={sub_as_of}"
        )

        price_low, price_high = parse_price_range(merged.get("priceRange", ""))
        lot_size = int(to_float(merged.get("minQty")))
        raw_min_amt = to_float(merged.get("minAmount"))
        min_amount = raw_min_amt if raw_min_amt > 0 else (price_high * lot_size)
        issue_size_text = str(merged.get("issueSize") or "N/A")
        issue_size_cr = parse_issue_size_cr(issue_size_text)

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
                sub_as_of=sub_as_of,
                allotment_date=allotment_date,
                strengths=[str(s) for s in (merged.get("strengths") or [])[:2]],
                risks=[str(r) for r in (merged.get("risks") or [])[:2]],
                info_url=str(merged.get("infoUrl") or "").strip(),
            )
        )

    return items


def score_listing_gains(ipo: IPOItem) -> Dict[str, Any]:
    """100-point GMP-free closing-day score based strictly on exchange demand & issue liquidity."""
    drivers: List[str] = []
    flags: List[str] = []

    # 1. QIB Subscription (40 pts — primary institutional conviction signal)
    if ipo.qib_x >= 30:
        qib_pts = 40
        drivers.append(f"Heavy QIB surge ({ipo.qib_x:.1f}x)")
    elif ipo.qib_x >= 15:
        qib_pts = 32
        drivers.append(f"Strong QIB demand ({ipo.qib_x:.1f}x)")
    elif ipo.qib_x >= 5:
        qib_pts = 22
        drivers.append(f"Solid QIB demand ({ipo.qib_x:.1f}x)")
    elif ipo.qib_x >= 2:
        qib_pts = 12
    else:
        qib_pts = 0
        flags.append(f"Low QIB participation ({ipo.qib_x:.1f}x)")

    # 2. NII / HNI Subscription (25 pts)
    if ipo.nii_x >= 40:
        nii_pts = 25
        drivers.append(f"Aggressive NII/HNI bidding ({ipo.nii_x:.1f}x)")
    elif ipo.nii_x >= 20:
        nii_pts = 19
        drivers.append(f"Strong NII/HNI bidding ({ipo.nii_x:.1f}x)")
    elif ipo.nii_x >= 8:
        nii_pts = 12
    elif ipo.nii_x >= 3:
        nii_pts = 6
    else:
        nii_pts = 0
        flags.append(f"Soft NII/HNI demand ({ipo.nii_x:.1f}x)")

    # 3. Overall Book & Breadth (20 pts: Total 12 + Retail 8)
    if ipo.total_x >= 25:
        total_pts = 12
        drivers.append(f"Broad oversubscription ({ipo.total_x:.1f}x total)")
    elif ipo.total_x >= 10:
        total_pts = 9
    elif ipo.total_x >= 5:
        total_pts = 5
    else:
        total_pts = 0
        flags.append(f"Subdued overall book ({ipo.total_x:.1f}x)")

    if ipo.retail_x >= 10:
        retail_pts = 8
    elif ipo.retail_x >= 4:
        retail_pts = 5
    elif ipo.retail_x >= 1.5:
        retail_pts = 2
    else:
        retail_pts = 0
    breadth_pts = total_pts + retail_pts

    # 4. Issue Size & Liquidity Profile (15 pts)
    if ipo.segment == "MAINBOARD" and 200 <= ipo.issue_size_cr <= 3500:
        liq_pts = 15
        drivers.append(f"Manageable Mainboard size ({ipo.issue_size_text})")
    elif ipo.segment == "MAINBOARD" and 0 < ipo.issue_size_cr < 200:
        liq_pts = 10
        flags.append(f"Smaller Mainboard issue ({ipo.issue_size_text}) — sharper listing swings likely")
    elif ipo.segment == "MAINBOARD" and ipo.issue_size_cr > 3500:
        liq_pts = 7
        flags.append(f"Large issue size ({ipo.issue_size_text}) — heavier Day-1 supply")
    elif ipo.segment == "SME":
        liq_pts = 5
        flags.append("SME IPO: larger lot size, lower liquidity & higher volatility")
    else:
        liq_pts = 8
        flags.append("Issue size unavailable — verify on RHP")

    score = qib_pts + nii_pts + breadth_pts + liq_pts

    # Demand profile & imbalance flags
    if ipo.total_x == 0.0 and ipo.qib_x == 0.0:
        demand_profile = "Data Missing"
        flags.append("Subscription book returned empty — check QIB/NII directly on NSE/BSE")
    elif ipo.qib_x >= 10.0 and ipo.nii_x >= 10.0:
        demand_profile = "Institutional & HNI Led"
    elif ipo.qib_x >= ipo.retail_x and ipo.qib_x >= 2.0:
        demand_profile = "Institutional Led"
    elif ipo.retail_x > 2.0 * max(ipo.qib_x, 0.1):
        demand_profile = "Retail-Heavy (Watch QIB)"
        if ipo.qib_x < 10.0:
            flags.append("Retail bidding outpacing QIB — verify institutional conviction before bidding")
    else:
        demand_profile = "Balanced Demand"

    if score >= 75 and ipo.qib_x >= 10.0 and ipo.nii_x >= 10.0:
        tier = "HIGH"
        verdict = "STRONG APPLY (Institutional Demand Confirmed — Verify RHP Valuation)"
    elif score >= 55 and ipo.qib_x >= 2.0:
        tier = "MODERATE"
        verdict = "SELECTIVE APPLY (Confirm QIB/NII Hold & Peer Valuation Before 4:00 PM)"
    else:
        tier = "LOW / SKIP"
        verdict = "SKIP FOR LISTING GAINS"

    return {
        "score": score,
        "tier": tier,
        "verdict": verdict,
        "demand_profile": demand_profile,
        "breakdown": f"QIB {qib_pts}/40 · NII {nii_pts}/25 · Breadth {breadth_pts}/20 · Liquidity {liq_pts}/15",
        "drivers": drivers,
        "flags": flags,
    }


def render_html_email(qualifying: List[Tuple[IPOItem, Dict[str, Any]]], today_str: str) -> str:
    cards: List[str] = []
    for ipo, res in qualifying:
        badge_bg = "#16a34a" if res["tier"] == "HIGH" else ("#d97706" if res["tier"] == "MODERATE" else "#dc2626")
        esc_name = html.escape(ipo.name)
        esc_symbol = html.escape(ipo.symbol)
        esc_segment = html.escape(ipo.segment)
        esc_size = html.escape(ipo.issue_size_text)
        esc_as_of = html.escape(ipo.sub_as_of)

        drivers_txt = " · ".join(html.escape(d) for d in res["drivers"]) if res["drivers"] else "Moderate closing-day demand"
        flags_html = "<br>".join(f"• {html.escape(f)}" for f in res["flags"]) if res["flags"] else "None major"

        strengths_html = ""
        if ipo.strengths:
            strengths_html = (
                "<div style='margin-top:8px;color:#166534;font-size:12.5px;'>"
                f"<b>DRHP Strengths:</b> {' | '.join(html.escape(s) for s in ipo.strengths)}</div>"
            )

        risk_notes_html = ""
        if ipo.risks:
            risk_notes_html = (
                "<div style='margin-top:6px;color:#475569;font-size:12.5px;'>"
                f"<b>DRHP Watchpoints:</b> {' | '.join(html.escape(r) for r in ipo.risks)}</div>"
            )

        info_link_html = ""
        if ipo.info_url.startswith(("http://", "https://")):
            esc_url = html.escape(ipo.info_url, quote=True)
            info_link_html = (
                f"<div style='margin-top:6px;font-size:12.5px;'>"
                f"<a href='{esc_url}' style='color:#2563eb;text-decoration:none;'>Official Info / RHP Reference ↗</a></div>"
            )

        cards.append(f"""
        <div style="border:1px solid #cbd5e1;border-radius:10px;margin-bottom:22px;overflow:hidden;font-family:Arial,Helvetica,sans-serif;">
          <!-- TOP: IPO NAME -->
          <div style="background:#0f172a;color:#ffffff;padding:16px 20px;">
            <div style="font-size:20px;font-weight:700;">
              {esc_name}
              <span style="font-size:11px;background:#334155;padding:3px 8px;border-radius:4px;margin-left:8px;vertical-align:middle;">{esc_segment}</span>
            </div>
            <div style="font-size:12px;color:#cbd5e1;margin-top:5px;">
              Symbol: <b>{esc_symbol}</b> &nbsp;|&nbsp; Closing Date: <b>{ipo.close_date}</b> &nbsp;|&nbsp; Broker Cutoff: ~4:00 PM IST &nbsp;|&nbsp; UPI Mandate: 5:00 PM IST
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
                <td style="padding:5px 0;color:#475569;"><b>Subscription Book As-Of</b></td>
                <td>{esc_as_of}</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>GMP Status</b></td>
                <td style="color:#64748b;">Discontinued (excluded from score per SEBI Dec 2026 advisory)</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>Issue Size</b></td>
                <td>{esc_size}</td>
              </tr>
              <tr>
                <td style="padding:5px 0;color:#475569;"><b>T+3 Schedule</b></td>
                <td>Open: {ipo.start_date} · Close: {ipo.close_date} · Allotment: {ipo.allotment_date} · <b>Listing: {ipo.listing_date}</b></td>
              </tr>
            </table>
            {strengths_html}
            {risk_notes_html}
            {info_link_html}
          </div>

          <!-- END: DEMAND-BASED CONVICTION SCORE -->
          <div style="padding:15px 20px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:13.5px;">
            <div style="font-size:15px;font-weight:700;color:{badge_bg};">
              DEMAND CONVICTION: {res['tier']} ({res['score']} / 100) &nbsp;|&nbsp; {res['demand_profile']}
            </div>
            <div style="margin-top:4px;font-size:12px;color:#475569;"><b>Score Breakdown:</b> {res['breakdown']}</div>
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
        f"Listing-day tip: Check NSE 09:00–09:45 AM pre-open equilibrium on Listing Day (T+3) and execute your exit plan carefully. "
        f"Data from ipoalerts.in &amp; ipos.markets (GMP excluded). Verify final QIB/NII numbers on NSE/BSE, peer valuation in the RHP, and UPI mandate before 4:00 PM IST.</p>"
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
        print(f"[{today_str}] Scored {ipo.symbol}: {res['score']}/100 ({res['tier']}) | {res['demand_profile']}")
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
            strengths=["Consistent revenue growth and improving margins", "Low post-issue leverage"],
            risks=["Client concentration in top 5 accounts"],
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
