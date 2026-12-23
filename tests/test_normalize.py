"""Unit tests for Indian place-name normalization and phonetic folding."""

from core_geocoder.normalize import (
    canonicalize_state_norm,
    classify_village_feature,
    normalize_name,
    phonetic_key,
)


def test_state_canonicalization_and_aliases():
    assert canonicalize_state_norm("UP") == "uttar pradesh"
    assert canonicalize_state_norm("Orissa") == "odisha"
    assert canonicalize_state_norm("CHHATISGARH") == "chhattisgarh"
    assert canonicalize_state_norm("Uttaranchal") == "uttarakhand"
    assert canonicalize_state_norm("NCT of Delhi") == "delhi"
    assert canonicalize_state_norm("Pondicherry") == "puducherry"
    assert (
        canonicalize_state_norm("The Dadra And Nagar Haveli And Daman And Diu")
        == "dadra and nagar haveli and daman and diu"
    )


def test_role_noise_word_stripping():
    assert normalize_name("Bhilwara District", role="district") == "bhilwara"
    assert normalize_name("Mandalgarh Tehsil", role="tehsil") == "mandalgarh"
    assert normalize_name("Ramgarh C.D. Block", role="tehsil") == "ramgarh"
    assert normalize_name("Barundani Gram Panchayat", role="panchayat") == "barundani"
    assert normalize_name("Barundani GP", role="panchayat") == "barundani"
    assert normalize_name("Chigicherla Village", role="village") == "chigicherla"
    assert normalize_name("ATHIVANNUR (PART)", role="village") == "athivannur"


def test_phonetic_key_transliteration_variants():
    assert phonetic_key("chikkaballapura") == phonetic_key("chikaballapur")
    assert phonetic_key("khandwa") == phonetic_key("khandva")
    assert phonetic_key("baleshwar") == phonetic_key("baleswar")
    assert phonetic_key("phulbani") == phonetic_key("fulbani")


def test_classify_village_feature():
    assert classify_village_feature("Chigicherla", "595153") == "village"
    assert classify_village_feature("THIRUVANANTHAPURAM (M CORP.)", "803312") == "urban_town"
    assert classify_village_feature("Burhi Dhing Reserved Forest", None) == "non_village"
    assert classify_village_feature("River Ganga", None) == "non_village"
