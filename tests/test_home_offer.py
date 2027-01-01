"""The homepage opens with the free first mark-up, its price and the link to the parent company.

Before this the only offer on the page was one line near the bottom, below the FAQ. The words
are asserted as visible text rather than as markup: a page that carries them in an attribute or
in the JSON-LD shows a visitor nothing. The price repeats what /wholesale says, because the button
under it opens that page. This offer replaced the free report and the 199 euro pilot on 2026-12-30.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import app

PAGE = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"

OFFER = (
    "Free first mark-up. Send one month of aged list and payments as a CSV. You get it back marked up: "
    "which invoices to chase, which to check first and which to leave alone, with the reason. "
    "Nothing goes out until you approve it. After that it is \u00a399 a month for the weekly ageing "
    "update and follow-up drafts."
)
CLOSING = (
    "Failed Payment Helper has no paying clients yet. The way in is one CSV from one merchant, with you "
    "approving every follow-up. The first mark-up of one month's aged list is free, and it is \u00a399 a month "
    "after that, with no recovery fee."
)
PARENT = "Built by Streamflow. See how Streamflow helps teams recover failed payments and keep revenue moving."
PARENT_URL = "https://streamflow.solutions/failed-payment-recovery"
HOW = '<section class="how" id="how">'


def _page() -> str:
    return PAGE.read_text(encoding="utf-8")


def _visible(markup: str) -> str:
    markup = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", markup)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _above_how_it_works() -> str:
    page = _page()
    assert page.count(HOW) == 1, "the How it works section moved, so nothing below was measured"
    return page[page.index("<body>") : page.index(HOW)]


def _offer() -> str:
    found = re.findall(r'(?s)<section class="offer" id="offer".*?</section>', _above_how_it_works())
    assert len(found) == 1, "the offer block is missing or sits below How it works"
    return found[0]


@pytest.mark.parametrize("words", [OFFER, PARENT], ids=["offer", "parent"])
def test_the_approved_words_are_visible_above_how_it_works(words):
    assert words in _visible(_above_how_it_works())


def test_the_closing_paragraph_is_the_approved_one():
    assert CLOSING in _visible(_page())


def test_the_offer_comes_straight_after_the_hero():
    page = _page()
    hero_end = page.index("</section>", page.index('<section class="hero">')) + len("</section>")
    assert page[hero_end:].lstrip().startswith('<section class="offer" id="offer"')


def test_the_offer_has_one_button_and_it_goes_to_the_wholesale_page():
    """Never a mailto: /wholesale says how to prepare the two files before anybody sends them."""
    links = re.findall(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', _offer())
    assert links == [("/wholesale", "Get my free mark-up")]
    client = TestClient(app)
    assert client.get("/wholesale").status_code == 200
    assert "Get my free mark-up" in client.get("/wholesale").text


def test_the_parent_link_is_body_text_and_goes_to_the_failed_payment_page():
    links = re.findall(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', _above_how_it_works())
    assert (PARENT_URL, PARENT) in links
    size = re.search(r"\.parent-link \{[^}]*font-size: (\d+)px", _page())
    assert size and int(size.group(1)) >= 16, "the parent link shrank to footer size"


def test_the_parent_link_comes_straight_after_the_offer():
    page = _page()
    offer_end = page.index("</section>", page.index('<section class="offer" id="offer"')) + len("</section>")
    assert page[offer_end:].lstrip().startswith('<p class="parent-link" id="parent">')


def test_every_page_with_a_price_names_the_same_one():
    """The homepage once said dollars and a first batch, one click away from euros and 30 days."""
    for name in ("index.html", "pricing.html", "terms.html", "wholesale.html", "wholesale-ar-demo/index.html"):
        text = _visible((PAGE.parent / name).read_text(encoding="utf-8"))
        assert "\u00a399 a month" in text, name
        assert "no recovery fee" in text.lower(), name
        assert "199" not in text, name


@pytest.mark.parametrize("name", ["index.html", "pricing.html"])
def test_no_button_asks_for_a_file_by_email(name):
    """/wholesale tells people to swap names for codes first, so nothing here may ask for the file itself."""
    page = PAGE.with_name(name).read_text(encoding="utf-8")
    assert not re.search(r'href="mailto:[^"]*CSV', page, re.IGNORECASE)
    assert "sample CSV" not in _visible(page)


def test_the_page_does_not_promise_a_draft_for_every_invoice():
    """app.invoice_chase.link_for refuses an invoice with no pay link, so "each one" was not true."""
    top = _visible(_above_how_it_works())
    assert "safe to chase and have a link to pay" in top
    assert "follow-up for each one" not in _visible(_page())


@pytest.mark.parametrize("name", ["pricing.html", "terms.html"])
def test_the_menu_wraps_on_a_phone(name):
    page = PAGE.with_name(name).read_text(encoding="utf-8")
    assert re.search(r"header\.top \{[^}]*flex-wrap:\s*wrap", page), name


def test_neither_block_is_hidden():
    page = _page()
    for name in ("offer", "parent-link"):
        rules = " ".join(re.findall(r"\." + name + r"\b[^{}]*\{([^}]*)\}", page))
        assert rules, name
        hidden = r"display:\s*none|visibility:\s*hidden|opacity:\s*0(?:\.0*)?\s*[;}!]|color:\s*(?:#fff\b|#ffffff\b|white\b|transparent)"
        assert not re.search(hidden, rules + ";", re.IGNORECASE), name
    assert not re.search(r'id="(?:offer|parent)"[^>]*(?:\bhidden\b|style=)', page)


def test_the_page_still_says_there_are_no_paying_clients():
    assert "Failed Payment Helper has no paying clients yet." in _visible(_page())
