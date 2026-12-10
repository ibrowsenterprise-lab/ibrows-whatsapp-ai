"""Reviewed climate briefings. New source revisions require editorial verification.

Keep publication, review and forecast-validity dates separate. These records do
not represent an automated ENSO or official-warning feed.
"""
from datetime import datetime, timedelta, timezone, date

CAT = timezone(timedelta(hours=2))
WARNINGS_URL = "https://www.metmalawi.gov.mw/weather-warnings/"
CLIMATE_BRIEFINGS = (
    {
        "title": "Global El Niño update",
        "source_name": "NOAA Climate Prediction Center",
        "source_url": "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_disc_dec2026/ensodisc.pdf",
        "issued_on": date(2026, 12, 10),
        "reviewed_on": date(2026, 12, 10),
        "review_due": date(2027, 1, 14),
        "valid_from": date(2026, 12, 10),
        "valid_until": date(2027, 3, 31),
        "summary": "NOAA estimates a greater than 81% chance of a strong to very strong El Niño during January–March 2027, with weakening expected afterward.",
        "scope": "Global climate outlook. This does not give the probability of drought at an individual farm.",
    },
    {
        "title": "Malawi seasonal context",
        "source_name": "DCCMS",
        "source_url": "https://www.metmalawi.gov.mw/products/seasonal-climate-outlook/the-2026-2027-seasonal-climate-outlook/",
        "issued_on": date(2026, 9, 2),
        "reviewed_on": date(2026, 12, 3),
        "review_due": date(2026, 12, 13),
        "valid_from": date(2026, 10, 1),
        "valid_until": date(2027, 3, 31),
        "summary": "For January–March 2027, below-normal rainfall is expected over southern and central Malawi, while normal-to-above-normal rainfall is expected over most northern areas.",
        "scope": "Regional seasonal outlook. Local heavy rain can still occur during a drier season; use district and short-range guidance for local decisions.",
    },
)


def climate_context(today=None):
    today = today if today is not None else datetime.now(CAT).date()
    briefings = []
    for record in CLIMATE_BRIEFINGS:
        if today < max(record["issued_on"], record["reviewed_on"], record["valid_from"]):
            continue
        expired = today > record["valid_until"]
        review_overdue = today >= record["review_due"]
        briefings.append({
            **record,
            "expired": expired,
            "review_overdue": review_overdue,
            "status": "Forecast period ended" if expired else "Update check overdue" if review_overdue else "Reviewed briefing",
            # Retain provenance but suppress advice after its review deadline.
            "display_summary": "Open the source for its latest guidance." if expired or review_overdue else record["summary"],
        })
    return {"climate_briefings": briefings, "official_warnings_url": WARNINGS_URL}


def climate_reply(today=None):
    context = climate_context(today)
    lines = ["*Munda Watch · Climate updates*", "Briefings checked by IBROWS; updates are not yet automatic."]
    for item in context["climate_briefings"]:
        lines.extend(("", f"*{item['title']} · {item['status']}*",
                      f"Issued {item['issued_on']:%d %b %Y}; checked {item['reviewed_on']:%d %b %Y}.",
                      f"Period: {item['valid_from']:%d %b %Y}–{item['valid_until']:%d %b %Y}.",
                      item["display_summary"], item["scope"], item["source_url"]))
    lines.extend(("", "Live official warning information is not connected. Check DCCMS; this is not an all-clear.", WARNINGS_URL,
                  "Send *MUNDA WATCH* for daily weather and field services, or *0* to talk to Jones."))
    return "\n".join(lines)


def register_climate_context(flask_app):
    """Supply fresh date checks when Gunicorn initializes the existing app."""
    if flask_app.extensions.get("munda_climate_context"):
        return
    from flask import request

    @flask_app.context_processor
    def _munda_climate_context():
        if request.path == "/agriculture/munda-watch" or request.path.startswith("/agriculture/munda-watch/"):
            return climate_context()
        return {}

    flask_app.extensions["munda_climate_context"] = True
