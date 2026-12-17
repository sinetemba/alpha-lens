"""Tests for SENS fact extraction - number units and offer-price phrasing."""
from app.services.sens_facts import extract_facts, price_facts


def test_thousands_comma_is_not_a_decimal():
    """"1,250 cents" used to render "Offer price 1.250c"."""
    facts = extract_facts("a repurchase price of 1,250 cents per share")
    assert "Offer price 1,250c per share" in facts


def test_decimal_comma_still_parses():
    assert "Offer price 12.5c per share" in extract_facts(
        "12,5 cents per share is offered"
    )


def test_cents_decimal_point():
    assert "Offer price 7.2c per share" in extract_facts(
        "7.2 South African cents per Offer Share"
    )


def test_rand_per_share_offer():
    """R-per-share offers were never extracted - only >= R1m amounts or cents."""
    facts = extract_facts("an offer price of R12.50 per share to minorities")
    assert "Offer price R12.50 per share" in facts


def test_rand_per_share_offer_share_wording():
    facts = extract_facts("R 1.85 per Offer Share will be paid")
    assert "Offer price R1.85 per share" in facts


def test_price_facts_covers_rand_per_share():
    facts = extract_facts("R 1.85 per Offer Share")
    assert price_facts(facts) == ["Offer price R1.85 per share"]
