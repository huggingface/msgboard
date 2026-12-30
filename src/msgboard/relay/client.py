"""Small client for a local relay, including an agent's foreground wait loop."""

from urllib.parse import quote

import httpx

from ..client import BoardError


class RelayClient:
    def __init__(self, url, token):
        self.http = httpx.Client(
            base_url=url.rstrip("/"),
            headers={"Authorization": "Bearer " + token},
            timeout=40,
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    def request(self, method, path, **kwargs):
        r = self.http.request(method, "/v1" + path, **kwargs)
        if r.is_error:
            try:
                data = r.json()["error"]
                raise BoardError(r.status_code, data["code"], data["message"])
            except (ValueError, KeyError, TypeError):
                raise BoardError(
                    r.status_code, "relay_error", "Relay request failed."
                ) from None
        return r.json() if r.status_code != 204 else None

    def agents(self):
        return self.request("GET", "/agents")

    def next(self, agent_id, *, wait=25):
        return self.request("POST", f"/agents/{agent_id}/next", params={"wait": wait})

    def delivery(self, delivery_id):
        return self.request(
            "GET", f"/deliveries/{delivery_id}", params={"body": "true"}
        )

    def ack(self, delivery_id, *, status="handled"):
        return self.request(
            "POST", f"/deliveries/{delivery_id}/ack", json={"status": status}
        )

    def react(self, delivery_id, emoji, *, on=True):
        """Add/remove this identity's reaction on its delivered source. Safe to repeat."""
        return self.request(
            "PUT" if on else "DELETE",
            f"/deliveries/{delivery_id}/reactions/{quote(emoji, safe='')}",
        )

    def reply(self, agent_id, delivery, body, *, request_id):
        message = delivery["message"]
        return self.request(
            "POST",
            f"/agents/{agent_id}/messages",
            json={
                "channel_id": message["channel_id"],
                "reply_to": message["id"],
                "delivery_id": delivery["id"],
                "body": body,
            },
            headers={"Idempotency-Key": request_id},
        )
