"""Contacts as vCard."""

from onpremvault.mail.vcard import to_vcard


def lines(contact: dict[str, object]) -> list[str]:
    content = to_vcard(contact)
    assert content.endswith(b"\r\n")
    assert all(len(line) <= 75 for line in content.split(b"\r\n"))
    return content.decode().replace("\r\n ", "").split("\r\n")[:-1]


def test_full_contact() -> None:
    address = {
        "street": "Ilica 1;\r\n2. kat",
        "city": "Zagreb",
        "state": "",
        "postalCode": "10000",
        "countryOrRegion": "Hrvatska",
    }
    contact = {
        "id": "c1",
        "displayName": "Ana Anić, dipl. ing.",
        "surname": "Anić",
        "givenName": "Ana",
        "middleName": None,
        "title": "dr.",
        "generation": "",
        "nickName": "Anči",
        "companyName": "Šljiva; d.o.o.",
        "department": "Prodaja",
        "jobTitle": "Voditeljica",
        "emailAddresses": [{"address": "ana@example.com", "name": "Ana"}, {"name": "none"}],
        "businessPhones": ["+385 1 111"],
        "homePhones": ["+385 1 222"],
        "mobilePhone": "+385 91 333",
        "businessAddress": address,
        "homeAddress": {},
        "birthday": "1980-02-29T11:59:00Z",
        "businessHomePage": "https://example.com",
        "imAddresses": ["ana@chat"],
        "categories": ["VIP", "A,B"],
        "personalNotes": "Prvi red\nDrugi \\ red\x00",
        "lastModifiedDateTime": "2026-01-02T03:04:05Z",
    }
    assert lines(contact) == [
        "BEGIN:VCARD",
        "VERSION:3.0",
        "FN:Ana Anić\\, dipl. ing.",
        "N:Anić;Ana;;dr.;",
        "NICKNAME:Anči",
        "ORG:Šljiva\\; d.o.o.;Prodaja",
        "TITLE:Voditeljica",
        "EMAIL;TYPE=INTERNET:ana@example.com",
        "TEL;TYPE=WORK,VOICE:+385 1 111",
        "TEL;TYPE=HOME,VOICE:+385 1 222",
        "TEL;TYPE=CELL:+385 91 333",
        "ADR;TYPE=WORK:;;Ilica 1\\;\\n2. kat;Zagreb;;10000;Hrvatska",
        "BDAY:1980-02-29",
        "URL:https://example.com",
        "X-IMPP:ana@chat",
        "CATEGORIES:VIP,A\\,B",
        "NOTE:Prvi red\\nDrugi \\\\ red",
        "REV:2026-01-02T03:04:05Z",
        "UID:c1",
        "END:VCARD",
    ]


def test_name_is_never_empty() -> None:
    assert "FN:Ana Anić" in lines({"givenName": "Ana", "surname": "Anić"})
    assert "FN:Tvrtka" in lines({"companyName": "Tvrtka"})
    assert "FN:a@example.com" in lines({"emailAddresses": [{"address": "a@example.com"}]})
    assert "FN:Unnamed" in lines({})


def test_long_lines_are_folded_between_characters() -> None:
    note = "š👩" * 100
    assert f"NOTE:{note}" in lines({"personalNotes": note})
