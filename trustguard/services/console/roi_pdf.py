"""Trial ROI report as a PDF (ReportLab, no browser needed)."""
from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

NAVY = colors.HexColor("#0B1B33")
TEAL = colors.HexColor("#0E7490")
GREY = colors.HexColor("#475569")
LINE = colors.HexColor("#DCE3EC")


def _money(v: float | None) -> str:
    return "n/a" if v is None else f"${v:,.0f}"


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def render(report: dict[str, Any], institution: str, plan: str, is_demo: bool) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.8 * inch, rightMargin=0.8 * inch,
                            topMargin=0.7 * inch, bottomMargin=0.7 * inch,
                            title=f"TrustGuard trial ROI report: {institution}", author="TrustGuard AI")
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Title"], fontName="Helvetica-Bold", fontSize=20, textColor=NAVY,
                        alignment=0, spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontName="Helvetica-Bold", fontSize=13, textColor=NAVY,
                        spaceBefore=14, spaceAfter=6)
    body = ParagraphStyle("b", parent=ss["BodyText"], fontName="Helvetica", fontSize=10, leading=14, textColor=colors.black)
    small = ParagraphStyle("s", parent=body, fontSize=8.5, leading=12, textColor=GREY)
    t, b, w = report["trustguard"], report["baseline"], report["window"]
    story: list[Any] = [
        Paragraph("TrustGuard AI: 60-day trial ROI report", h1),
        Paragraph(f"{institution} &middot; {plan.title()} plan &middot; "
                  f"{w['start'][:10]} to {w['end'][:10]} &middot; {w['transactions']:,} transactions", small),
    ]
    if is_demo:
        story.append(Paragraph("<b>Demo data.</b> This report was produced from fictional, software-generated "
                               "transactions. It is not a result from a real institution.", small))
    story += [
        Spacer(1, 10),
        Paragraph("Summary", h2),
        Paragraph(
            f"During the trial TrustGuard ran in observe mode beside the existing process. It flagged "
            f"<b>{t['fraud_caught']}</b> confirmed fraud transactions against <b>{b['fraud_caught']}</b> for the current "
            f"method, including <b>{report['fraud_caught_only_by_trustguard']}</b> the current method missed, worth "
            f"<b>{_money(report['additional_fraud_dollars_caught'])}</b>. Projected over a year that is "
            f"<b>{_money(report['projected_annual_additional_savings'])}</b> of additional fraud caught against a "
            f"subscription of <b>{_money(report['annual_subscription_cost'])}</b>.", body),
        Paragraph("Side by side", h2),
    ]
    rows = [
        ["", "TrustGuard", "Current method"],
        ["Alerts raised", f"{t['alerts']:,}", f"{b['alerts']:,}"],
        ["Alerts per day", f"{t['alerts_per_day']:.1f}", f"{b['alerts_per_day']:.1f}"],
        ["Confirmed fraud caught", f"{t['fraud_caught']:,}", f"{b['fraud_caught']:,}"],
        ["Share of confirmed fraud caught (recall)", _pct(t["recall"]), _pct(b["recall"])],
        ["Alerts that were confirmed fraud (precision)", _pct(t["precision"]), _pct(b["precision"])],
        ["Fraud dollars caught", _money(t["fraud_dollars_caught"]), _money(b["fraud_dollars_caught"])],
        ["Dollars at risk flagged", _money(t["dollars_at_risk_flagged"]), _money(b["dollars_at_risk_flagged"])],
        ["Alerts cleared as legitimate (known false positives)", f"{t['known_false_positives']:,}",
         f"{b['known_false_positives']:,}"],
    ]
    tbl = Table(rows, colWidths=[3.3 * inch, 1.5 * inch, 1.5 * inch])
    tbl.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), "Helvetica", 9.5), ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9.5),
        ("TEXTCOLOR", (1, 0), (1, 0), TEAL), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE), ("BOTTOMPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(tbl)
    story += [
        Paragraph("Projected value", h2),
        Table([
            ["Additional fraud caught during the trial", _money(report["additional_fraud_dollars_caught"])],
            ["Projected additional fraud caught per year", _money(report["projected_annual_additional_savings"])],
            ["Annual subscription", _money(report["annual_subscription_cost"])],
            ["Projected net annual benefit", _money(report["projected_net_annual_benefit"])],
            ["Return on subscription", "n/a" if report["roi_multiple"] is None else f"{report['roi_multiple']:.1f}x"],
        ], colWidths=[4.8 * inch, 1.5 * inch], style=TableStyle([
            ("FONT", (0, 0), (-1, -1), "Helvetica", 9.5), ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE), ("FONT", (0, 3), (-1, 3), "Helvetica-Bold", 9.5)])),
        Paragraph("Method and limits", h2),
        Paragraph(f"Current method: {report['baseline_description']}.", body),
    ]
    for n in report["notes"]:
        story.append(Paragraph(f"&bull; {n}", body))
    story += [Spacer(1, 14), Paragraph(f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by TrustGuard AI.", small)]
    doc.build(story)
    return buf.getvalue()
