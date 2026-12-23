"""Contacts: one ``.json`` and one derived ``.vcf`` per contact."""

from io import BytesIO
from itertools import batched
from typing import Any

from onpremvault.graph.client import GraphError
from onpremvault.mail.job import Listing, MailboxJob, folder_tree, without_annotations
from onpremvault.mail.text import file_name, folder_path, parse_time, url_id
from onpremvault.mail.vcard import to_vcard
from onpremvault.storage import Item

PAGE = 100
DEFAULT_FOLDER = "default"
VCARD_VERSION = "vcf1"  # change it when the conversion changes


def back_up_contacts(job: MailboxJob) -> None:
    """List all contacts in every run; only new and changed ones are stored."""
    folders = [(DEFAULT_FOLDER, ("Contacts",), "/contacts")]
    params = {"$top": str(PAGE)}
    for folder, names in folder_tree(
        job, "/contactFolders", "/contactFolders/{}/childFolders", params
    ):
        folders.append((folder["id"], names, f"/contactFolders/{url_id(folder['id'])}/contacts"))

    listings = []
    succeeded = True
    done: set[str] = set()  # in case the default folder is also listed as a folder
    for folder_id, names, url in folders:
        scope = f"contact:{job.mailbox.user_id}:{folder_id}"
        path = folder_path("pim", job.mailbox.address, "contacts", *names)
        try:
            for contacts in batched(job.collection(url, params), PAGE, strict=False):
                new = [contact for contact in contacts if contact["id"] not in done]
                done.update(contact["id"] for contact in new)
                _store(job, scope, path, new)
            listings.append(Listing(scope, complete=True))
        except GraphError as error:
            job.error(scope, error)
            succeeded = False
    job.finish(
        "contact",
        listings,
        {folder_id for folder_id, *_ in folders},
        succeeded=succeeded,
        path_of=lambda folder_id: f"/contactFolders/{url_id(folder_id)}",
        derived="contact-vcf",
    )


def _store(job: MailboxJob, scope: str, folder: str, contacts: list[dict[str, Any]]) -> None:
    items: dict[str, tuple[Item, dict[str, Any]]] = {}
    for contact in contacts:
        contact = without_annotations(contact)
        key = f"contact:{job.mailbox.user_id}:{contact['id']}"
        path = f"{folder}/{file_name(None, contact.get('displayName'), key, '')}"
        modified = parse_time(contact.get("lastModifiedDateTime"))
        version = contact["changeKey"]
        original = Item(key, scope, "contact", f"{path}.json", modified, version)
        derived = Item(
            key.replace("contact:", "contact-vcf:", 1),
            scope.replace("contact:", "contact-vcf:", 1),
            "contact-vcf",
            f"{path}.vcf",
            modified,
            f"{version}/{VCARD_VERSION}",
        )
        items[original.key] = (original, contact)
        items[derived.key] = (derived, contact)
    for item in job.reuse([item for item, _ in items.values()]):
        contact = items[item.key][1]
        if item.kind == "contact":
            job.put_json(item, contact)
        else:
            job.put(item, BytesIO(to_vcard(contact)))
