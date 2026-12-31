"""Users with OneDrives behind the fake Graph server, next to SharePoint sites."""

from fake_graph import Received, Reply, graph_error
from fake_sharepoint import FakeDrive, FakeSharePoint, FakeSite


class FakeOneDrives(FakeSharePoint):
    """A SharePoint whose tenant also has users. Their drives are on personal sites."""

    def __init__(self) -> None:
        super().__init__()
        self.users: dict[str, dict[str, str]] = {}
        self.owners: dict[str, FakeSite] = {}
        self.used: dict[str, int] = {}

    def user(self, id: str, address: str, *, mail: bool = True, guest: bool = False) -> None:
        self.users[id] = {
            "id": id,
            "userPrincipalName": address,
            "userType": "Guest" if guest else "Member",
        } | ({"mail": address} if mail else {})

    def onedrive(self, id: str, address: str, drive: str) -> FakeDrive:
        """Add a user with a OneDrive; Microsoft keeps a hidden second library there."""
        self.user(id, address)
        site = self.site(f"/personal/{id}", personal=True, host="example-my.sharepoint.com")
        site.drive(f"{drive}-cache", "PersonalCacheLibrary").file("c1", "cache.bin", b"cache")
        self.owners[id] = site
        return site.drive(drive, "Documents")

    def answer(self, request: Received) -> Reply:
        parts = request.path.strip("/").split("/")
        if parts[0] != "users":
            return super().answer(request)
        for pattern, reply in self.failures.items():
            if pattern in request.path:
                return reply
        if len(parts) == 1:
            users = list(self.users.values())
            if condition := request.query.get("$filter"):
                users = [u for u in users if f"mail eq '{u.get('mail')}'" in condition[0]]
            return self._page(users, request)
        name = parts[1].replace("%40", "@")
        user = next(
            (u for u in self.users.values() if name in (u["id"], u["userPrincipalName"])), None
        )
        if user is None:
            return graph_error(404, "Request_ResourceNotFound")
        if len(parts) == 2:
            return Reply(json=user)
        site = self.owners.get(user["id"])
        if parts[2:] != ["drive"] or site is None:
            return graph_error(404, "ResourceNotFound")
        id = next(id for id in site.drives if not id.endswith("-cache"))
        return Reply(json={"id": id, "quota": {"used": self.used.get(user["id"], 0)}})
