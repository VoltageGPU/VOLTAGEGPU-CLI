"""Shared fixtures: a fake API behind httpx.MockTransport, so no test touches the network."""

from __future__ import annotations

import base64
import functools
import inspect
import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
import pytest

from volt.sdk.client import VoltageGPUClient
from volt.sdk.config import Config

TEST_KEY = "volt_" + "a" * 32 + "_" + "b" * 32


def plain(encoded: str) -> str:
    """Decode a base64 word: the internal supplier names are never written in clear, tests included."""
    return base64.b64decode(encoded).decode("ascii")


# The supplier names that errors are scrubbed of, and the stem of the adjective dropped with them
# (ending "sed" or "zed"). test_package.py fails on any file that spells one of them in clear.
SUPPLIER_NAMES = tuple(plain(e) for e in ("Y2VsaXVt", "bGl1bQ==", "Yml0dGVuc29y", "dGFyZ29u", "ZGF0dXJh"))
ADJECTIVE_STEM = plain("ZGVjZW50cmFsaQ==")

# Shapes captured from the production API on 2026-10-10 (trimmed).
STANDARD_MACHINES = [
    {"machine_id": "a292aae7-2767-44b0-803b-12cc3ab47012", "name": "2x NVIDIA RTX A5000", "provider": "standard",
     "confidential_compute": False, "gpu_type": "NVIDIA RTX A5000", "gpu_count": 2, "gpu_memory_gb": 24,
     "price_per_hour": 0.59, "price_per_gpu_hour": 0.3, "price": 0.59, "available": True, "available_gpu_count": 2,
     "location": {"city": "Oakton", "country": "United States", "country_code": "US"}, "cpu_cores": 16, "ram_gb": 125,
     "disk_gb": 900, "max_cuda_version": "13"},
    {"machine_id": "d088a695-bbe8-4ee3-8fee-be39da2f3eb4", "name": "NVIDIA L40S", "provider": "standard",
     "confidential_compute": False, "gpu_type": "NVIDIA L40S", "gpu_count": 1, "gpu_memory_gb": 45, "price_per_hour": 0.7,
     "price_per_gpu_hour": 0.7, "price": 0.7, "available": True, "available_gpu_count": 1,
     "location": {"city": "Las Vegas", "country": "United States", "country_code": "US"}},
    {"machine_id": "fd78c800-3255-4d66-bd64-077fb2e86e70", "name": "NVIDIA RTX A6000", "provider": "standard",
     "confidential_compute": False, "gpu_type": "NVIDIA RTX A6000", "gpu_count": 1, "gpu_memory_gb": 48,
     "price_per_hour": 0.78, "price": 0.78, "available": True, "available_gpu_count": 1, "location": {}},
]
CONFIDENTIAL_MACHINES = [
    {"name": "NVIDIA H100 - Small [Confidential VM]", "price": 6.95, "total_gpu_count": 8, "provider": "confidential",
     "resource_name": "h100-small", "gpu_type": "NVIDIA-H100", "gpu_count": 1, "vcpu": 12000, "memory": 175000,
     "confidential_compute": True},
    {"name": "NVIDIA RTX Pro 6000B - Small [Confidential VM]", "price": 3.8, "total_gpu_count": 9, "provider": "confidential",
     "resource_name": "rtx6000b-small", "gpu_type": "NVIDIA-RTX6000B", "gpu_count": 1, "vcpu": 32000, "memory": 128000,
     "confidential_compute": True},
]
STANDARD_TEMPLATES = {"success": True, "items": [
    {"id": "bb50bd64-e363-4adc-8111-1d44c8e36807", "name": "PyTorch 2.12 - CUDA 13", "description": "Official PyTorch",
     "category": "PyTorch", "provider": "standard", "default": True},
    {"id": "30612657-5da8-4c89-84af-0edd12bbc47c", "name": "CUDA 13 (full toolkit)", "description": "Bare CUDA",
     "category": "CUDA", "provider": "standard", "default": False},
]}
STANDARD_POD = {"id": "fda79e1c-9784-4207-85f8-a980840bb9c9", "name": "cli-e2e", "status": "RUNNING", "phase": None,
                "gpu_type": "NVIDIA RTX A5000", "gpu_count": 2, "hourly_price": 0.59,
                "ssh_command": "ssh root@147.135.114.178 -p 40400", "provider": "standard", "confidential_compute": False}
# Since 2026-12-06 the API names the key file in the command of a VM or a dedicated machine, since 2026-12-07 in a sandbox's.
VM_SSH = "ssh -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.7 -p 30022"
VM_POD = {"id": "wrk-abc123", "name": "wrk-abc123", "status": "RUNNING", "provider_status": "running",
          "resource_name": "rtx6000b-small", "gpu_type": "Confidential GPU", "gpu_count": 1, "hourly_price": 3.8,
          "ssh_host": "203.0.113.7", "ssh_port": 30022, "ssh_user": "ubuntu", "ssh_ready": True,
          "ssh_command": VM_SSH, "provider": "confidential", "confidential_compute": True}
SSH_KEYS = [{"id": "key_1", "name": "laptop", "publicKey": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExample me@laptop",
             "createdAt": "2026-10-09T10:00:00.000Z"}]

Handler = Callable[[httpx.Request], httpx.Response]


class FakeApi:
    """Routes (METHOD, path) to canned answers and records every request."""

    def __init__(self) -> None:
        self.routes: Dict[Tuple[str, str], Any] = {}
        self.requests: List[httpx.Request] = []

    def on(self, method: str, path: str, status: int = 200, body: Any = None, handler: Optional[Handler] = None) -> "FakeApi":
        self.routes[(method.upper(), path)] = handler or (status, body)
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"success": False, "error": "Not found"})
        if callable(route):
            return route(request)
        status, body = route
        if body is None:
            return httpx.Response(status)
        return httpx.Response(status, json=body)

    def sent(self, method: str, path: str) -> List[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def json_of(self, method: str, path: str, index: int = -1) -> Any:
        return json.loads(self.sent(method, path)[index].content)


@pytest.fixture(autouse=True)
def no_real_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must never reach the real API (only tests marked `live` may)."""
    if request.node.get_closest_marker("live"):
        return

    def refuse(self: httpx.HTTPTransport, req: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unit test tried a real network call to {req.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture(autouse=True)
def empty_home(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No unit test reads the SSH keys or the API key of the person who runs it."""
    if request.node.get_closest_marker("live"):
        return
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)


@pytest.fixture
def api() -> FakeApi:
    fake = FakeApi()
    fake.on("GET", "/api/volt/pods", body=[])
    fake.on("GET", "/api/volt/ssh-keys", body=SSH_KEYS)
    return fake


@pytest.fixture
def client(api: FakeApi) -> VoltageGPUClient:
    cfg = Config(api_key=TEST_KEY, base_url="https://api.test.voltagegpu.com/api", source="test")
    return VoltageGPUClient(cfg, transport=httpx.MockTransport(api))


# The real bundle of tests/fixtures was made on 2026-10-09 (21:54 UTC, Intel collateral of the same day).
# Offline, voltage-verify 0.3.0 refuses Intel collateral older than 30 days: the tests verify that bundle
# as of the next day (`at`, taken by 0.2.4 and 0.3.0), so they pass on any date. The shipped code keeps
# the verifier's own clock and limits.
BUNDLE_DAY = datetime(2026, 10, 10, tzinfo=timezone.utc)
# What voltage-verify 0.3.0 says an offline VERIFIED did not check (Report.limits).
OFFLINE_LIMIT = "TCB and revocation from the bundle's Intel collateral, not checked against Intel today"


def names_offline_limit() -> bool:
    """voltage-verify 0.3.0 and later name the limit of an offline run (and take accept_offline_tcb); 0.2.x do not."""
    from voltage_verify.verify import verify_bundle

    return "accept_offline_tcb" in inspect.signature(verify_bundle).parameters


@pytest.fixture
def on_bundle_day(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """voltage-verify judges the fixture bundle as of BUNDLE_DAY: certificates, CRLs and collateral age."""
    import voltage_verify.verify as vv

    real = vv.verify_bundle

    @functools.wraps(real)  # the signature seen by verify_gpu stays the real one
    def verify_bundle(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("at", BUNDLE_DAY)
        return real(*args, **kwargs)

    monkeypatch.setattr(vv, "verify_bundle", verify_bundle)
    return BUNDLE_DAY


@pytest.fixture
def cli_env(api: FakeApi, monkeypatch: pytest.MonkeyPatch, tmp_path) -> FakeApi:
    """Make every CLI invocation use the fake API and an isolated HOME."""
    monkeypatch.setenv("VOLT_API_KEY", TEST_KEY)
    monkeypatch.delenv("VOLTAGEGPU_API_KEY", raising=False)
    monkeypatch.delenv("VOLT_BASE_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    import volt.cli.state as state_mod

    real = state_mod.VoltageGPUClient

    def factory(config: Config) -> VoltageGPUClient:
        return real(config, transport=httpx.MockTransport(api))

    monkeypatch.setattr(state_mod, "VoltageGPUClient", factory)
    return api
