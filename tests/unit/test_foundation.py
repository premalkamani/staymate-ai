from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from function.staymate import catalog, dates, pricing, speech
from function.staymate.models import (AvailabilityInput, BookingAccessInput, CancelBookingInput,
                                      CreateBookingInput, envelope)

TODAY = date(2026, 12, 11)
QID = "q_" + "A" * 22


# ---------------------------------------------------------------- dates

def test_hotel_today_uses_ist():
    # 20:00 UTC on the 10th is 01:30 IST on the 11th
    assert dates.hotel_today(datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)) == date(2026, 12, 11)
    assert dates.hotel_today(datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)) == date(2026, 12, 10)


def test_hotel_today_rejects_naive():
    with pytest.raises(ValueError):
        dates.hotel_today(datetime(2026, 12, 10))


def test_valid_stay():
    stay = dates.validate_stay("2026-12-18", "2026-12-20", TODAY)
    assert stay.nights == 2


def test_same_day_check_in_allowed():
    assert dates.validate_stay("2026-12-11", "2026-12-12", TODAY).nights == 1


@pytest.mark.parametrize("ci,co,code", [
    ("2026-12-10", "2026-12-12", "past_date"),
    ("2026-12-18", "2026-12-18", "bad_range"),
    ("2026-12-18", "2026-12-17", "bad_range"),
    ("2026-12-18", "2027-01-02", "too_long"),          # 15 nights
    ("2027-12-12", "2027-12-13", "too_far"),           # 366 days ahead
    ("2026-02-30", "2026-03-02", "invalid_date"),
    ("18/12/2026", "2026-12-20", "invalid_date"),
])
def test_invalid_stays(ci, co, code):
    with pytest.raises(dates.StayError) as e:
        dates.validate_stay(ci, co, TODAY)
    assert e.value.code == code


def test_boundaries_allowed():
    assert dates.validate_stay("2026-12-18", "2027-01-01", TODAY).nights == 14
    assert dates.validate_stay("2027-12-11", "2027-12-12", TODAY).nights == 1  # exactly 365 days


def test_speak_date():
    assert dates.speak_date(date(2026, 12, 18)) == "Friday, 18 December 2026"


# ---------------------------------------------------------------- pricing

def test_totals_and_formatting():
    assert pricing.stay_total_paise(catalog.ROOM_TYPES["deluxe"], 2) == 800_000
    assert pricing.format_inr(800_000) == "₹8,000"
    assert pricing.format_inr(12_345_678_00) == "₹1,23,45,678"
    assert pricing.speak_inr(9_100_000) == "91,000 rupees"
    assert pricing.format_inr(250_050) == "₹2,500.50"
    with pytest.raises(ValueError):
        pricing.stay_total_paise(catalog.ROOM_TYPES["suite"], 0)


def test_catalog_matches_spec():
    rt = catalog.ROOM_TYPES
    assert (rt["standard"].capacity, rt["standard"].max_guests, rt["standard"].nightly_rate_paise) == (5, 2, 250_000)
    assert (rt["deluxe"].capacity, rt["deluxe"].max_guests, rt["deluxe"].nightly_rate_paise) == (3, 3, 400_000)
    assert (rt["suite"].capacity, rt["suite"].max_guests, rt["suite"].nightly_rate_paise) == (2, 4, 650_000)
    assert set(catalog.DEFAULT_HOTEL_INFO) == set(catalog.HOTEL_INFO_TOPICS)


# ---------------------------------------------------------------- speech

def test_reference_normalization_and_spelling():
    assert speech.normalize_reference(" sm-k7p 3ax ") == "SMK7P3AX"
    assert speech.REFERENCE_PATTERN.match("SMK7P3AX")
    assert not speech.REFERENCE_PATTERN.match("SMK7P3A0")   # 0 not in alphabet
    assert speech.spell_reference("SMK7P3AX") == "S, M, K as in Kilo, seven, P as in Papa, three, A as in Alpha, X as in X-ray"
    # D-028 numeric references and four-digit codes: digit by digit, leading zeros kept (strings)
    assert speech.REFERENCE_PATTERN.match("583729") and speech.REFERENCE_PATTERN.match("004567")
    assert not speech.REFERENCE_PATTERN.match("58372") and not speech.REFERENCE_PATTERN.match("5837290")
    assert speech.spell_reference("583729") == "five, eight, three, seven, two, nine"
    assert speech.spell_reference("004567") == "zero, zero, four, five, six, seven"
    assert speech.CODE_PATTERN.match("0426") and speech.CODE_PATTERN.match("482913")
    assert not speech.CODE_PATTERN.match("12345") and not speech.CODE_PATTERN.match("426")


@pytest.mark.parametrize("spoken,expected", [
    ("five eight three seven two nine", "583729"),
    ("5 8 3-7 2 9", "583729"),
    ("oh oh four five six seven", "004567"),
    ("double five three seven two nine", "553729"),
    ("S M Kilo seven Papa three Alpha X-ray", "SMK7P3AX"),
    ("SM K as in Kilo 7 P as in Papa 3 A as in Alpha X as in X-ray", "SMK7P3AX"),
])
def test_spoken_references_are_normalized(spoken, expected):
    assert speech.normalize_reference(spoken) == expected


@pytest.mark.parametrize("spoken,expected", [("four eight two six", "4826"), ("48 26", "4826"), ("oh four two six", "0426"),
                                             ("forty eight twenty six", None), ("four eight two", None)])
def test_spoken_codes_are_normalized_or_rejected(spoken, expected):
    out = speech.normalize_code(spoken)
    assert (out if speech.CODE_PATTERN.match(out) else None) == expected
    assert speech.spell_digits("042913") == "zero, four, two, nine, one, three"


def test_reference_alphabet_avoids_confusables():
    for ch in "01IOLSBGZ58Q2":
        assert ch not in speech.REFERENCE_ALPHABET


# ---------------------------------------------------------------- models

def test_availability_input_strict():
    m = AvailabilityInput(check_in="2026-12-18", check_out="2026-12-20", guests=2)
    assert m.room_type is None
    for bad in ({"guests": 0}, {"guests": 5}, {"room_type": "penthouse"}, {"phone": "+1555"}):
        with pytest.raises(ValidationError):
            AvailabilityInput(**{"check_in": "2026-12-18", "check_out": "2026-12-20", "guests": 2, **bad})


def test_create_booking_input():
    m = CreateBookingInput(quote_id=QID, guest_name="  Priya   Sharma ", caller_confirmed=True)
    assert m.guest_name == "Priya Sharma"
    for bad in ({"quote_id": "q_short"}, {"guest_name": "R2-D2"}, {"guest_name": "x"},
                {"guest_name": "Robert'); DROP TABLE"}, {"caller_phone": "+15551234567"}):
        with pytest.raises(ValidationError):
            CreateBookingInput(**{"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True, **bad})


def test_booking_access_input_normalizes():
    m = BookingAccessInput(reference="sm k7p-3ax", verification_code="042 913")
    assert (m.reference, m.verification_code) == ("SMK7P3AX", "042913")
    for bad in ({"reference": "XX123456"}, {"verification_code": "12345"}, {"verification_code": "12a456"}):
        with pytest.raises(ValidationError):
            BookingAccessInput(**{"reference": "SMK7P3AX", "verification_code": "042913", **bad})
    # Two-phase (D-026): without a token the call is phase one (read-back only), so confirmation is optional
    # in the schema and enforced by the service.
    m = CancelBookingInput(reference="SMK7P3AX", verification_code="042913")
    assert m.caller_confirmed is False and m.confirmation_token is None


def test_envelope():
    e = envelope("confirmed", "Booked.", {"x": 1}, trace_id="t-1")
    assert e == {"ok": True, "status": "confirmed", "message": "Booked.", "data": {"x": 1},
                 "retryable": False, "trace_id": "t-1"}
    assert envelope("error", "Try later.", trace_id="t", retryable=True)["ok"] is False
