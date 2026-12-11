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

    def rpc(self, name, arguments):
        response = self.client.post(f"rpc/{name}", json=arguments)
        response.raise_for_status()
        return response.json()
