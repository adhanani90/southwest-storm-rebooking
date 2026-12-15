import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def load_settings():
    load_dotenv(ROOT / ".env")


class Supabase:
    def __init__(self):
        load_settings()
        url = os.getenv("NEXT_PUBLIC_SUPABASE_URL")
        key = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not url or not key:
            raise RuntimeError("Set NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SECRET_KEY in .env.")
        headers = {"apikey": key}
        if not key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {key}"
        self.client = httpx.Client(base_url=url.rstrip("/") + "/rest/v1/", headers=headers, timeout=10)

    def select(self, table, **filters):
        response = self.client.get(table, params=filters)
        response.raise_for_status()
        return response.json()

    def select_all(self, table, *, order, **filters):
        rows = []
        while True:
            response = self.client.get(
                table, params={**filters, "order": order, "limit": 500, "offset": len(rows)},
                headers={"Prefer": "count=exact"},
            )
            response.raise_for_status()
            page = response.json()
            rows.extend(page)
            total = response.headers.get("Content-Range", "").rsplit("/", 1)[-1]
            if not page or (total.isdigit() and len(rows) >= int(total)):
                return rows

    def upsert_suggestion(self, suggestion):
        response = self.client.post(
            "rebooking_suggestions", params={"on_conflict": "booking_id"},
            headers={"Prefer": "resolution=merge-duplicates"}, json=suggestion,
        )
        response.raise_for_status()

    def rpc(self, name, arguments):
        response = self.client.post(f"rpc/{name}", json=arguments)
        response.raise_for_status()
        return response.json()
