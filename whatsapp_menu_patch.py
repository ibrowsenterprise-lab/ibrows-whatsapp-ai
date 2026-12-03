"""Safe multilingual WhatsApp service-menu routing for the IBROWS AI assistant.

Installed through the existing Gunicorn post_worker_init hook. The original
handoff/CRM logic stays responsible for requests for a human.
"""

from datetime import date
from munda_climate import climate_reply
from urllib.parse import urlencode

from munda_watch import DCCMS_DISTRICT_OUTLOOKS, DISTRICTS, PATH as MUNDA_PATH, district_outlook
from munda_weather import DCCMS_DAILY_URL, FORECAST_PREVIEWS, LICENSE_URL, daily_forecast, whatsapp_weather_reply

MUNDA_MENU = """*Munda Watch · El Niño farm preparedness*
Reply with a number.

1. Daily weather
2. Seasonal rainfall outlook
3. Register a field
4. Report a field problem
5. Forecast languages
6. My Field
7. Climate updates and warning links

0. Talk to Jones
Type MENU for all IBROWS services."""

MUNDA_LANGUAGES = (
    ("weather", "English"),
    ("nyengo", "Chichewa"),
    *((command, details[0]) for command, details in FORECAST_PREVIEWS.items()),
)
MUNDA_DISTRICT_STEPS = ("MUNDA_DISTRICT", "MUNDA_SEASONAL", "MUNDA_REGISTER", "MUNDA_REPORT")
MUNDA_FIELD_FORMS = {
    "MUNDA_REGISTER": ("register", "Register a field"),
    "MUNDA_REPORT": ("report", "Report a field problem"),
}
MY_FIELD_PROMPT = (
    "Send *MY FIELD* followed by the reference on your registration or report confirmation, "
    "from the same WhatsApp number you entered on the form."
)


def _my_field_reply(core, customer_number, text):
    if text == "my field":
        return MY_FIELD_PROMPT
    if not text.startswith("my field "):
        return None
    reference = core._extract_website_service_reference(text)
    if not reference:
        return MY_FIELD_PROMPT
    item = core._website_request_by_reference_for_whatsapp(customer_number, reference)
    if not item or item["service_key"] != "MUNDA_WATCH":
        return "I couldn't find a Munda Watch request for that reference and WhatsApp number. Check the reference or send *0* for help."

    payload = item.get("payload") or {}
    district = payload.get("district")
    status = core.SERVICE_REQUEST_STATUSES.get(item.get("status"), "Status unavailable")
    lines = [f"*My Field · {reference}*", f"Status: {status}"]
    for key, label in (
        ("request_type", "Request"), ("district", "District"), ("crop", "Crop"),
        ("planting_date", "Planting date"), ("water_source", "Water source"),
    ):
        if payload.get(key):
            lines.append(f"{label}: {payload[key]}")
    if district in DISTRICTS:
        forecast = daily_forecast(district)
        if forecast:
            day = forecast["rows"][0]
            lines.extend((
                "",
                f"*Forecast near {district} · {day['date']:%d %b} from {day['from_time']} CAT*",
                f"{day['rain_mm']:g} mm rain · {day['temp_low']}–{day['temp_high']}°C · wind up to {day['wind_kmh']} km/h",
                "Period ends at 02:00 CAT the next morning.",
                f"MET Norway data, aggregated by IBROWS ({LICENSE_URL}).",
                f"Send *WEATHER {district.upper()}* for the six-day forecast.",
            ))
        else:
            lines.extend(("", f"District forecast unavailable. Official DCCMS forecast: {DCCMS_DAILY_URL}"))
    lines.extend(("", "Send *0* to talk to Jones or *MUNDA WATCH* for the farm menu."))
    return "\n".join(lines)


def _numbered_options(labels):
    return "\n".join(f"{number}. {label}" for number, label in enumerate(labels, 1))


def _seasonal_outlook_reply(district, base_url):
    outlook = district_outlook(district, date.today())
    if outlook:
        issued = outlook["issued_on"].strftime("%d %B %Y")
        body = f"Saved September edition. Issued by DCCMS on {issued}.\n\n{outlook['summary']}\n\nOfficial district bulletin:\n{outlook['source_url']}"
    else:
        body = f"No current seasonal outlook is available here.\n\nOfficial DCCMS seasonal bulletins:\n{DCCMS_DISTRICT_OUTLOOKS}"
    return (
        f"*{district} · Seasonal rainfall outlook*\n\n{body}\n\n"
        "For the reviewed regional climate briefing and warning links, send *MUNDA WATCH*, then *7*.\n\n"
        f"Daily weather and field services:\n{base_url}{MUNDA_PATH}\n\n"
        "Send *MUNDA WATCH* to choose another service."
    )


def _munda_numbered_reply(core, customer_number, text):
    if text in {"munda watch", "mundawatch"}:
        core.set_customer_menu_state(customer_number, "MUNDA")
        return MUNDA_MENU
    if not (text.isascii() and text.isdecimal() and text != "0" and len(text) <= 2):
        return None

    state = core.get_customer_menu_state(customer_number) or ""
    number = int(text)
    base_url = core.IBROWS_PUBLIC_BASE_URL.rstrip("/")
    if state == "MUNDA":
        if 1 <= number <= len(MUNDA_DISTRICT_STEPS):
            state = MUNDA_DISTRICT_STEPS[number - 1]
            core.set_customer_menu_state(customer_number, state)
            return "*Choose your district*\nReply with its number.\n\n" + _numbered_options(DISTRICTS)
        if number == 5:
            return whatsapp_weather_reply("MUNDA LANGUAGES", base_url)
        if number == 6:
            return MY_FIELD_PROMPT
        if number == 7:
            return climate_reply()
        return "Choose a number from 1 to 7, or send 0 to talk to Jones."
    if state in MUNDA_DISTRICT_STEPS:
        if 1 <= number <= len(DISTRICTS):
            district = DISTRICTS[number - 1]
            if state == "MUNDA_SEASONAL":
                reply = _seasonal_outlook_reply(district, base_url)
                core.clear_customer_menu_state(customer_number)
                return reply
            if state in MUNDA_FIELD_FORMS:
                action, label = MUNDA_FIELD_FORMS[state]
                query = urlencode({"district": district})
                core.clear_customer_menu_state(customer_number)
                return (
                    f"*{district} · {label}*\n\n"
                    f"{base_url}{MUNDA_PATH}/{action}?{query}\n\n"
                    "Send *MUNDA WATCH* to choose another service."
                )
            core.set_customer_menu_state(customer_number, f"MUNDA_LANG:{district}")
            return (
                f"*{district} · Choose your forecast language*\n\n"
                + _numbered_options(label for _, label in MUNDA_LANGUAGES)
            )
        return f"Choose a district number from 1 to {len(DISTRICTS)}, or send MUNDA WATCH to start again."
    if state.startswith("MUNDA_LANG:"):
        district = state.removeprefix("MUNDA_LANG:")
        if district not in DISTRICTS:
            return None
        if 1 <= number <= len(MUNDA_LANGUAGES):
            command, _ = MUNDA_LANGUAGES[number - 1]
            reply = whatsapp_weather_reply(f"{command} {district}", base_url)
            core.clear_customer_menu_state(customer_number)
            return f"{reply}\n\nFor another forecast, send *MUNDA WATCH*."
        return f"Choose a language number from 1 to {len(MUNDA_LANGUAGES)}, or send MUNDA WATCH to start again."

ENGLISH_MENU = """Welcome to IBROWS Enterprise 👋
What can we help you with? Reply with a number.

1. Career & Jobs
2. Scholarships & Opportunities
3. Business Registration & Support
4. Website, AI & Automation
5. Graphic Design & Branding
6. Social Media, Digital Marketing & Content Creation (videos and jingles)
7. Photo Restoration
8. Cleaning Services
9. Car Wash
10. Fumigation
11. Landscaping
12. Construction & Property Improvement
13. Agro Dealing

0. Talk to Jones (human assistance)

Type MENU to see this list again."""

CHICHEWA_MENU = """Takulandirani ku IBROWS Enterprise 👋
Tumizani nambala ya ntchito yomwe mukufuna.

1. Ntchito ndi thandizo la ma CV
2. Ma scholarship ndi mwayi wamaphunziro
3. Kulembetsa bizinesi ndi upangiri
4. Mawebsite, AI ndi automation
5. Graphic design ndi branding
6. Social media, digital marketing ndi kupanga content (makanema ndi jingles)
7. Kukonza zithunzi zakale
8. Kuyeretsa nyumba ndi maofesi
9. Kutsuka magalimoto
10. Fumigation
11. Kukonza minda ndi malo (landscaping)
12. Zomangamanga ndi kukonza nyumba
13. Kugula ndi kugulitsa zokolola

0. Lankhulani ndi Jones (munthu)

Tumizani MENU kuti muonenso mndandandawu."""

TUMBUKA_MENU = """Takupokelerani ku IBROWS Enterprise 👋
Sankhani nambala ya ntchito iyo mukukhumba.

1. Kupenja ntchito na ma CV
2. Scholarships na mipata ya masambiro
3. Kulembeska bizinesi na wovwiri
4. Mawebsite, AI na automation
5. Graphic design na branding
6. Social media, digital marketing na kupanga content (mavidiyo na jingles)
7. Kunozga vithuzi vyakale
8. Cleaning services
9. Car wash
10. Fumigation
11. Landscaping
12. Construction na property improvement
13. Agro dealing — kugura na kuguliska vyakurya

0. Yowoyani na Jones (munthu)

Tumizgani MENU kuti muwonenso mndandanda."""

NUMBER_ROUTE = {
    "0": "JONES", "1": "CAREER", "2": "SCHOLARSHIP",
    "3": "BUSINESS", "4": "DIGITAL", "5": "MEDIA",
    "6": "MEDIA", "7": "PHOTO", "8": "CLEANING",
    "9": "CAR_WASH", "10": "FUMIGATION", "11": "LANDSCAPING",
    "12": "CONSTRUCTION", "13": "AGRO", "14": "MEDIA",
}


def _menu_language(message):
    text = " ".join(str(message or "").casefold().split())
    if any(word in text for word in (
        "chitumbuka", "tumbuka", "ndioneko", "mipata ya", "yowoyani",
    )):
        return TUMBUKA_MENU
    if any(word in text for word in (
        "chichewa", "chinyanja", "nyanja", "ndiwonetseni",
        "ndionetseni", "ndipatseni",
    )):
        return CHICHEWA_MENU
    return ENGLISH_MENU


def _local_menu_request(message):
    text = " ".join(str(message or "").casefold().split())
    return (
        any(phrase in text for phrase in (
            "ndioneko ma service anu", "ndioneko ma services anu",
            "ndioneko service zanu", "ndioneko ntchito zanu",
            "ndiwonetseni ntchito zanu", "ndionetseni ntchito zanu",
            "ndipatseni menu", "ndiwonetseni menu",
            "mundionetseko ntchito zanu",
        ))
        or (
            "menu" in text and
            any(lang in text for lang in (
                "chichewa", "chinyanja", "nyanja", "chitumbuka", "tumbuka",
            ))
        )
    )


def install_whatsapp_menu_fix(flask_app):
    """Patch only menu discovery and numbering; preserve customer handovers."""
    import sys

    core = sys.modules.get("app")
    if core is None:
        import app as core

    if getattr(core, "_ibrows_multilingual_menu_fixed", False):
        return

    original_menu_intent = core.is_main_service_menu_request
    original_number_route = core._main_menu_selection
    original_menu_handler = core.handle_numbered_service_menu

    core.MAIN_SERVICE_MENU = ENGLISH_MENU

    def menu_intent(message):
        return _local_menu_request(message) or original_menu_intent(message)

    def menu_selection(text):
        normalized = " ".join(str(text or "").casefold().split())
        if normalized in NUMBER_ROUTE:
            return NUMBER_ROUTE[normalized]
        return original_number_route(text)

    def menu_handler(customer_number, customer_name, customer_message):
        text = " ".join(str(customer_message or "").strip().casefold().split())
        field_reply = _my_field_reply(core, customer_number, text)
        if field_reply is not None:
            return {"action": "REPLY", "reply": field_reply}
        munda_reply = _munda_numbered_reply(core, customer_number, text)
        if munda_reply is not None:
            return {"action": "REPLY", "reply": munda_reply}

        weather_reply = whatsapp_weather_reply(customer_message, core.IBROWS_PUBLIC_BASE_URL)
        if weather_reply is not None:
            return {"action": "REPLY", "reply": weather_reply}

        if _local_menu_request(customer_message):
            core.set_customer_menu_state(customer_number, "MAIN")
            return {"action": "REPLY", "reply": _menu_language(customer_message)}

        result = original_menu_handler(
            customer_number, customer_name, customer_message
        )
        if isinstance(result, dict) and result.get("action") == "REPLY":
            result = dict(result)
            result["reply"] = str(result.get("reply") or "").replace(
                "Please choose a number from 0 to 12",
                "Please choose a number from 0 to 13",
            )
        return result

    core.is_main_service_menu_request = menu_intent
    core._main_menu_selection = menu_selection
    core.handle_numbered_service_menu = menu_handler
    core._ibrows_multilingual_menu_fixed = True
    print("IBROWS WHATSAPP MULTILINGUAL MENU FIX READY: 1-13 and 0", flush=True)
