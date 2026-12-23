"""Contacts as vCard 3.0 (RFC 2426), derived from Graph's JSON."""

from collections.abc import Iterable
from typing import Any

from onpremvault.mail.text import clean


def to_vcard(contact: dict[str, Any]) -> bytes:
    """Write one contact. What vCard cannot express is only in the JSON."""

    def text(name: str) -> str:
        return clean(contact.get(name))

    def strings(name: str) -> list[str]:
        return [clean(value) for value in contact.get(name) or [] if value]

    name = [text(n) for n in ("surname", "givenName", "middleName", "title", "generation")]
    shown = (
        text("displayName")
        or " ".join(part for part in (name[1], name[2], name[0]) if part)
        or text("companyName")
        or next((clean(email.get("address")) for email in _emails(contact)), "")
        or "Unnamed"
    )
    lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{_escape(shown)}", f"N:{_join(name)}"]

    def add(prefix: str, value: str) -> None:
        if value:
            lines.append(f"{prefix}:{_escape(value)}")

    add("NICKNAME", text("nickName"))
    organisation = [text("companyName"), text("department")]
    if any(organisation):
        lines.append(f"ORG:{_join(organisation)}")
    add("TITLE", text("jobTitle"))
    add("ROLE", text("profession"))
    for email in _emails(contact):
        add("EMAIL;TYPE=INTERNET", clean(email.get("address")))
    for phone in strings("businessPhones"):
        add("TEL;TYPE=WORK,VOICE", phone)
    for phone in strings("homePhones"):
        add("TEL;TYPE=HOME,VOICE", phone)
    add("TEL;TYPE=CELL", text("mobilePhone"))
    for kind, field in (("WORK", "business"), ("HOME", "home"), ("POSTAL", "other")):
        address = contact.get(f"{field}Address") or {}
        parts = [
            clean(address.get(n))
            for n in ("street", "city", "state", "postalCode", "countryOrRegion")
        ]
        if any(parts):
            lines.append(f"ADR;TYPE={kind}:{_join(['', '', *parts])}")
    if birthday := text("birthday"):
        lines.append(f"BDAY:{birthday[:10]}")
    add("URL", text("businessHomePage"))
    for address in strings("imAddresses"):
        add("X-IMPP", address)
    if categories := strings("categories"):
        lines.append("CATEGORIES:" + ",".join(_escape(value) for value in categories))
    add("NOTE", text("personalNotes"))
    if modified := text("lastModifiedDateTime"):
        lines.append(f"REV:{modified}")
    add("UID", clean(contact.get("id")))
    lines.append("END:VCARD")
    return b"".join(_fold(line) for line in lines)


def _emails(contact: dict[str, Any]) -> list[dict[str, Any]]:
    return [email for email in contact.get("emailAddresses") or [] if email.get("address")]


def _join(parts: Iterable[str]) -> str:
    return ";".join(_escape(part) for part in parts)


def _escape(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    return "".join(char for char in value if char >= " " or char == "\t")


def _fold(line: str) -> bytes:
    """Break a line after at most 75 bytes, never inside a character."""
    folded, length = [], 0
    for char in line:
        size = len(char.encode())
        if length + size > 75:
            folded.append("\r\n ")
            length = 1
        folded.append(char)
        length += size
    return "".join(folded).encode() + b"\r\n"
