"""Minimal Lambda Cloud API client (https://docs.lambda.ai/api/cloud). Standard library only."""

import json
import os
import time
import urllib.error
import urllib.request
from typing import Optional

BASES = (
    "https://cloud.lambda.ai/api/v1",
    "https://cloud.lambdalabs.com/api/v1",
    "https://cloud.lambda.com/api/v1",
)


class LambdaError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code = status, code


class LambdaAPI:
    def __init__(self, api_key: Optional[str] = None, base: Optional[str] = None):
        self.key = api_key or os.environ.get("LAMBDA_API_KEY")
        if not self.key:
            raise SystemExit("Set LAMBDA_API_KEY (from https://cloud.lambda.ai/api-keys) to use Lambda.")
        self.base = base or os.environ.get("LAMBDA_API_BASE")
        self._last_call = 0.0
        self._last_launch = 0.0

    def _find_base(self) -> str:
        """The docs have moved domains over time; use the first that answers."""
        for base in BASES:
            try:
                self._raw("GET", base + "/instance-types")
                return base
            except LambdaError as e:
                if e.status in (401, 403):
                    raise
            except (urllib.error.URLError, OSError):
                continue
        raise SystemExit("Couldn't reach the Lambda API; set LAMBDA_API_BASE")

    def _raw(self, method: str, url: str, body: Optional[dict] = None) -> dict:
        # Documented limit: about one request per second
        wait = 1.05 - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(
            url, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                     "User-Agent": "homie-cloudtest"},
        )
        for attempt in range(6):
            self._last_call = time.time()
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                try:
                    err = json.loads(e.read()).get("error", {})
                except ValueError:
                    err = {}
                code = err.get("code", "")
                if e.code == 429 or (e.code >= 500 and attempt < 5):
                    time.sleep(2 + attempt * 3)
                    continue
                raise LambdaError(e.code, code, err.get("message", str(e)) + (f" ({err['suggestion']})" if err.get("suggestion") else ""))
        raise LambdaError(429, "global/rate-limited", "still rate limited after retries")

    def call(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        if not self.base:
            self.base = self._find_base()
        return self._raw(method, self.base + path, body)

    # ------------------------------------------------------------------

    def instance_types(self) -> dict:
        return self.call("GET", "/instance-types").get("data", {})

    def available(self, min_gpus: int = 1) -> list[dict]:
        """[{name, region, price, gpus, description}] that can be launched now, cheapest first."""
        out = []
        for name, info in self.instance_types().items():
            it = info.get("instance_type", {})
            gpus = it.get("specs", {}).get("gpus", 0)
            if gpus < min_gpus:
                continue
            for region in info.get("regions_with_capacity_available", []):
                out.append({
                    "name": name, "region": region["name"], "gpus": gpus,
                    "price": it.get("price_cents_per_hour", 0) / 100,
                    "description": it.get("gpu_description") or it.get("description", name),
                })
        return sorted(out, key=lambda o: (o["price"], o["name"]))

    def launch(self, instance_type: str, region: str, ssh_key: str, name: str) -> str:
        # Documented limit: one launch per 12 seconds
        wait = 12.5 - (time.time() - self._last_launch)
        if wait > 0:
            time.sleep(wait)
        self._last_launch = time.time()
        data = self.call("POST", "/instance-operations/launch", {
            "region_name": region, "instance_type_name": instance_type,
            "ssh_key_names": [ssh_key], "name": name,
        })["data"]
        return data["instance_ids"][0]

    def instances(self) -> list[dict]:
        return self.call("GET", "/instances").get("data", [])

    def instance(self, instance_id: str) -> dict:
        return self.call("GET", f"/instances/{instance_id}").get("data", {})

    def terminate(self, instance_ids: list[str]) -> None:
        if instance_ids:
            self.call("POST", "/instance-operations/terminate", {"instance_ids": instance_ids})

    def add_ssh_key(self, name: str, public_key: str) -> str:
        return self.call("POST", "/ssh-keys", {"name": name, "public_key": public_key})["data"]["id"]

    def delete_ssh_key(self, key_id: str) -> None:
        self.call("DELETE", f"/ssh-keys/{key_id}")

    def ssh_keys(self) -> list[dict]:
        return self.call("GET", "/ssh-keys").get("data", [])
