"""Verify time-sensitive briefings and their public website/WhatsApp paths."""
from datetime import date
from flask import Flask, render_template_string
import pytest
import munda_climate as climate
import munda_watch as watch
import whatsapp_menu_patch as menu


def test_publication_and_validity_boundaries():
    assert climate.climate_context(date(2026, 8, 31))["climate_briefings"] == []
    before = climate.climate_context(date(2026, 12, 2))["climate_briefings"]
    assert before == []  # Neither review had happened yet.
    before_noaa = climate.climate_context(date(2026, 12, 9))["climate_briefings"]
    assert [b["source_name"] for b in before_noaa] == ["DCCMS"]
    current = climate.climate_context(date(2026, 12, 10))["climate_briefings"]
    assert [b["source_name"] for b in current] == ["NOAA Climate Prediction Center", "DCCMS"]
    assert len(current) == 2
    assert all(b["display_summary"] == b["summary"] for b in current)


def test_review_deadline_hides_old_advice_without_losing_source():
    assert not climate.climate_context(date(2027, 1, 13))["climate_briefings"][0]["review_overdue"]
    briefing = climate.climate_context(date(2027, 1, 14))["climate_briefings"][0]
    assert briefing["review_overdue"] and not briefing["expired"]
    assert briefing["summary"] not in briefing["display_summary"]
    assert briefing["status"] == "Update check overdue"
    reply = climate.climate_reply(date(2027, 1, 14))
    assert briefing["summary"] not in reply
    assert briefing["source_url"] in reply


def test_expired_periods_do_not_present_old_forecasts():
    briefings = climate.climate_context(date(2027, 4, 1))["climate_briefings"]
    assert all(b["expired"] for b in briefings)
    reply = climate.climate_reply(date(2027, 4, 1))
    assert all(b["summary"] not in reply for b in briefings)
    assert "Forecast period ended" in reply


def test_default_uses_malawi_time():
    from datetime import datetime, timezone
    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 9, 22, 30, tzinfo=timezone.utc).astimezone(tz)
    original = climate.datetime
    try:
        climate.datetime = Clock
        assert len(climate.climate_context()["climate_briefings"]) == 2
    finally:
        climate.datetime = original


@pytest.mark.parametrize("language", ["en", "ny"])
def test_home_and_results_render_sources_and_warning_unknown(language, monkeypatch):
    app = Flask(__name__)
    app.add_url_rule(watch.PATH, endpoint="munda_watch_page", view_func=lambda: "")
    monkeypatch.setattr(watch, "daily_forecast", lambda district: None)
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 10)
    monkeypatch.setattr(watch, "date", FixedDate)
    with app.test_request_context('/?lang=' + language):
        common = dict(actions=watch.ACTIONS, districts=watch.DISTRICTS, crops=watch.CROPS,
                      water_sources=watch.WATER_SOURCES, values={},
                      **climate.climate_context(date(2026, 12, 10)))
        home = render_template_string(watch.PAGE, action=None, **common)
        assert "not an all-clear" in home
        assert "Updates are not yet automatic" in home or "zosintha sizinayambe" in home
        assert "10 Dec 2026" in home
        assert "81%" in home
        assert 'aria-current="page"' in home
        for district in watch.DISTRICTS:
            area = watch.field_payload("check", {"district": district, "crop": "Maize"})
            html = render_template_string(watch.PAGE, action="check", area=area, **common)
            assert district in html
            assert "Check official DCCMS warnings" in html
            assert "saved September district summary" in html
            assert "temporarily unavailable" in html


def test_numbered_climate_service_preserves_human_handoff():
    class Core:
        IBROWS_PUBLIC_BASE_URL = "https://www.ibrowsenterprise.com"
        def get_customer_menu_state(self, number):
            return "MUNDA"
    core = Core()
    reply = menu._munda_numbered_reply(core, "test", "7")
    assert "Climate updates" in reply
    assert "not an all-clear" in reply
    assert menu._munda_numbered_reply(core, "test", "0") is None
    assert menu._munda_numbered_reply(core, "test", "6") == menu.MY_FIELD_PROMPT
    assert "1 to 7" in menu._munda_numbered_reply(core, "test", "8")


def test_gunicorn_context_is_scoped_and_idempotent(monkeypatch):
    app = Flask(__name__)
    original = climate.climate_context
    monkeypatch.setattr(climate, "climate_context", lambda: original(date(2026, 12, 10)))
    climate.register_climate_context(app)
    climate.register_climate_context(app)
    assert len(app.template_context_processors[None]) == 2
    with app.test_request_context(watch.PATH):
        assert "NOAA" in render_template_string("{{ climate_briefings[0].source_name }}")
    with app.test_request_context("/agriculture/marketplace"):
        assert render_template_string("{{ climate_briefings is defined }}") == "False"
