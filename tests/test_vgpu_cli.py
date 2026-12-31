"""The `vgpu` command against a simulated API: catalogue, up with --ttl, ps, exec, scp, rm,
attest, whoami, and the documented exit codes. No network, no ssh binary."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, List

import httpx
import pytest

import volt.cli.vgpu as vgpu_mod
from volt.cli.vgpu import main

from .conftest import OFFLINE_LIMIT, TEST_KEY, VM_SSH, names_offline_limit

VM_TIERS = {"tiers": [
    {"resourceName": "rtx6000b-small", "displayName": "RTX PRO 6000 Small", "kind": "gpu", "tee": "Intel TDX", "gpuType": "RTX6000B",
     "gpuCount": 1, "vcpu": 32, "memoryGb": 128, "pricePerHour": 3.8, "available": 4, "gpuAttestation": True},
    {"resourceName": "h100-small", "displayName": "H100 Small", "kind": "gpu", "tee": "Intel TDX", "gpuType": "H100",
     "gpuCount": 1, "vcpu": 12, "memoryGb": 175, "pricePerHour": 6.95, "available": 0, "gpuAttestation": True},
    {"resourceName": "cpu-small-amd", "displayName": "CPU Server - Small", "kind": "cpu", "tee": "AMD SEV-SNP", "gpuType": "",
     "gpuCount": 0, "vcpu": 4, "memoryGb": 54, "pricePerHour": 0.27, "available": 3, "gpuAttestation": False},
]}
STANDARD = [{"machine_id": "a292aae7-2767-44b0-803b-12cc3ab47012", "name": "2x NVIDIA RTX A5000", "provider": "standard",
             "confidential_compute": False, "gpu_type": "NVIDIA RTX A5000", "gpu_count": 2, "price_per_hour": 0.59,
             "available_gpu_count": 2, "cpu_cores": 16, "ram_gb": 125}]
DEDICATED = [{"resourceName": "h200-bm-8", "machine_id": "h200-bm-8", "name": "8x H200", "gpuModel": "H200", "gpuCount": 8,
              "vcpu": 192, "pricePerHour": 40.0, "available": 1, "tier": "dedicated", "enclave": "none"}]
SNAPSHOT = {"sandboxes": {"templates": [
    {"resourceName": "sandbox-small", "name": "Small", "vcpu": 1, "memoryGb": 2, "diskGb": 10, "images": ["ubuntu-24.04"],
     "pricePerHour": 0.09, "pausedPricePerHour": 0.01, "available": 5}]}}
VM_LISTED = {"id": "wrk-1", "name": "wrk-1", "status": "RUNNING", "provider_status": "running", "resource_name": "rtx6000b-small",
             "tier": "confidential", "hourly_price": 3.8, "ssh_ready": True, "ssh_command": VM_SSH,
             "provider": "confidential", "confidential_compute": True}
CPU_LISTED = {**VM_LISTED, "id": "wrk-2", "resource_name": "cpu-small-amd", "hourly_price": 0.27,
              "ssh_command": "ssh -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.8 -p 30023"}
BOX_LISTED = {"id": "sbx-row", "name": "b1", "status": "RUNNING", "pricePerHour": 0.09,
              "sshCommand": "ssh -i ~/.ssh/voltagegpu_ed25519 root@198.51.100.4 -p 2201"}


def machines(request: httpx.Request) -> httpx.Response:
    provider = request.url.params.get("provider")
    return httpx.Response(200, json={"standard": STANDARD, "dedicated": DEDICATED}.get(provider, []))


@pytest.fixture
def api(cli_env, monkeypatch, tmp_path):
    cli_env.on("GET", "/api/confidential/vm/tiers", body=VM_TIERS)
    cli_env.on("GET", "/api/volt/machines", handler=machines)
    cli_env.on("GET", "/api/pricing/snapshot", body=SNAPSHOT)
    cli_env.on("GET", "/api/volt/sandboxes", body={"sandboxes": []})
    monkeypatch.setattr(vgpu_mod, "_sleep", lambda s: None)
    monkeypatch.setattr(vgpu_mod, "_tool", lambda name: name)
    return cli_env


def run(capsys, *args: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exc:
        main(list(args))
    out = capsys.readouterr()
    code = exc.value.code
    return (code if isinstance(code, int) else 0), out.out, out.err


class FakeRun:
    def __init__(self, codes: List[int] | None = None, on_call=None) -> None:
        self.calls: List[List[str]] = []
        self.inputs: List[Any] = []
        self.codes = list(codes or [])
        self.on_call = on_call

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.inputs.append(kwargs.get("input"))
        if self.on_call:
            self.on_call(list(argv))

        class R:
            returncode = self.codes.pop(0) if self.codes else 0
            stdout = b"4242\n"
            stderr = b""
        return R()


# ------------------------------------------------------------------ ls

def test_ls_json_cheapest_first_and_sold_out_hidden(api, capsys) -> None:
    code, out, _ = run(capsys, "ls", "--json")
    assert code == 0
    offers = json.loads(out)
    prices = [o["price_per_hour"] for o in offers]
    assert prices == sorted(prices)
    assert {o["kind"] for o in offers} == {"vm", "cpu", "standard", "baremetal", "sandbox"}
    assert "h100-small" not in [o["tier"] for o in offers]
    vm = next(o for o in offers if o["tier"] == "rtx6000b-small")
    assert vm["confidential"] is True and vm["tee"] == "Intel TDX"
    assert next(o for o in offers if o["kind"] == "standard")["confidential"] is False


def test_ls_filters(api, capsys) -> None:
    _, out, _ = run(capsys, "ls", "--kind", "vm", "--json", "--all")
    assert [o["tier"] for o in json.loads(out)] == ["rtx6000b-small", "h100-small"]
    _, out, _ = run(capsys, "ls", "--gpu", "a5000", "--json")
    assert [o["kind"] for o in json.loads(out)] == ["standard"]


def test_ls_human_output_never_shows_the_key(api, capsys) -> None:
    code, out, err = run(capsys, "ls")
    assert code == 0 and "rtx6000b-small" in out and TEST_KEY not in out + err


# ------------------------------------------------------------------ up

def vm_deploy(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "podId": "row-1", "workloadUid": "wrk-1", "resourceName": "rtx6000b-small",
                                     "hourlyPrice": 3.8, "sudoPassword": "s3cret-pass", "hardStopAt": "2026-10-27T15:00:00.000Z"})


def test_up_vm_translates_ttl_to_hardstop_and_waits(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    code, out, _ = run(capsys, "up", "rtx6000b-small", "--name", "train1", "--ttl", "1h", "-y", "--json")
    assert code == 0
    body = api.json_of("POST", "/api/confidential/vm/deploy")
    assert body == {"name": "train1", "resource_name": "rtx6000b-small", "hardstop_hours": 1.0}
    data = json.loads(out)
    assert data["id"] == "wrk-1" and data["kind"] == "vm" and data["ssh_ready"] is True
    assert data["ssh"] == "ssh -p 30022 -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.7"
    assert len(api.sent("GET", "/api/volt/pods")) == 1  # the machine is ready: no other round, each one is billed time
    assert "s3cret-pass" not in out  # the sudo password is never printed unless asked


def test_up_standard_sandbox_baremetal_bodies(api, capsys) -> None:
    api.on("POST", "/api/volt/pods", handler=lambda r: httpx.Response(201, json={"success": True, "pod": {"id": "pod-9", "hourly_price": 0.59}}))
    api.on("POST", "/api/volt/sandboxes", body={"success": True, "podId": "sbx-row", "hourlyPrice": 0.09, "sandbox": {"id": "sbx-row"}})
    assert run(capsys, "up", "a292aae7-2767-44b0-803b-12cc3ab47012", "--name", "s1", "--ttl", "90m", "-y", "--no-wait", "--json")[0] == 0
    assert api.json_of("POST", "/api/volt/pods") == {"provider": "standard", "name": "s1",
                                                    "machine_id": "a292aae7-2767-44b0-803b-12cc3ab47012", "auto_terminate_hours": 2}
    assert run(capsys, "up", "sandbox-small", "--name", "b1", "--ttl", "2h", "-y", "--no-wait", "--json")[0] == 0
    assert api.json_of("POST", "/api/volt/sandboxes") == {"templateName": "sandbox-small", "image": "ubuntu-24.04", "name": "b1",
                                                         "deleteTimeoutSec": 7200, "idleTimeoutSec": 300, "sshKeyIds": ["key_1"]}
    assert run(capsys, "up", "h200-bm-8", "--name", "m1", "--ttl", "3h", "-y", "--no-wait", "--json")[0] == 0
    assert api.json_of("POST", "/api/volt/pods") == {"provider": "dedicated", "name": "m1", "machine_id": "h200-bm-8",
                                                    "hardstop_hours": 3, "ssh_key_ids": ["key_1"]}


STANDARD_TIER = "a292aae7-2767-44b0-803b-12cc3ab47012"
# The answer of POST /api/volt/pods (standard) when the account has several SSH keys and none was named.
SEVERAL_KEYS = {"success": False, "status_code": 400,
                "error": "ssh_key_id is required when your account has more than one SSH key. List your keys with GET /api/volt/ssh-keys."}


def test_up_standard_passes_the_ssh_key_id(api, capsys) -> None:
    api.on("POST", "/api/volt/pods", handler=lambda r: httpx.Response(201, json={"success": True, "pod": {"id": "pod-9", "hourly_price": 0.59}}))
    code, _, _ = run(capsys, "up", STANDARD_TIER, "--name", "s1", "--ttl", "1h", "-y", "--no-wait", "--json", "--ssh-key-id", "key_7")
    assert code == 0
    assert api.json_of("POST", "/api/volt/pods") == {"provider": "standard", "name": "s1", "machine_id": STANDARD_TIER,
                                                    "auto_terminate_hours": 1, "ssh_key_id": "key_7"}
    assert api.sent("GET", "/api/volt/ssh-keys") == []  # an own key cannot read them: never asked


def test_up_standard_takes_a_single_ssh_key_id(api, capsys) -> None:
    code, _, err = run(capsys, "up", STANDARD_TIER, "--name", "s1", "--ttl", "1h", "-y", "--ssh-key-id", "key_7", "--ssh-key-id", "key_8")
    assert code == 2 and "one SSH key" in err
    assert api.sent("POST", "/api/volt/pods") == []


def test_up_standard_several_ssh_keys_says_pass_ssh_key_id(api, capsys) -> None:
    api.on("POST", "/api/volt/pods", status=400, body=SEVERAL_KEYS)
    code, out, err = run(capsys, "up", STANDARD_TIER, "--name", "s1", "--ttl", "1h", "-y", "--no-wait", "--json")
    assert code == 2
    error = json.loads(out)["error"]
    assert error["code"] == "SSH_KEY_ID_REQUIRED" and error["exit_code"] == 2 and error["http_status"] == 400
    assert "several SSH keys" in error["message"] and "--ssh-key-id" in error["message"]
    assert "voltagegpu ssh-keys list" in error["message"] and "Nothing was charged" in error["message"]
    code, _, err = run(capsys, "up", STANDARD_TIER, "--name", "s1", "--ttl", "1h", "-y", "--no-wait")
    assert code == 2 and "--ssh-key-id" in err


def test_up_standard_other_400_is_left_as_is(api, capsys) -> None:
    api.on("POST", "/api/volt/pods", status=400,
           body={"success": False, "error": "ssh_key_id is not a valid key id. List your keys with GET /api/volt/ssh-keys."})
    code, out, _ = run(capsys, "up", STANDARD_TIER, "--name", "s1", "--ttl", "1h", "-y", "--no-wait", "--json", "--ssh-key-id", "bad key")
    assert code == 2 and json.loads(out)["error"]["code"] == "HTTP_400"


def test_up_requires_ttl_and_yes_when_not_interactive(api, capsys) -> None:
    code, _, err = run(capsys, "up", "rtx6000b-small", "--name", "x")
    assert code == 2 and "--ttl" in err
    code, _, err = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h")
    assert code == 2 and "-y" in err
    assert api.sent("POST", "/api/confidential/vm/deploy") == []


def test_up_ttl_out_of_bounds_is_usage_error(api, capsys) -> None:
    code, _, err = run(capsys, "up", "h200-bm-8", "--name", "m", "--ttl", "4d", "-y")
    assert code == 2 and "72h" in err
    assert api.sent("POST", "/api/volt/pods") == []


def test_up_unknown_or_sold_out_tier(api, capsys) -> None:
    assert run(capsys, "up", "nope-xl", "--name", "x", "--ttl", "1h", "-y")[0] == 5
    assert run(capsys, "up", "h100-small", "--name", "x", "--ttl", "1h", "-y")[0] == 7


def test_up_max_price_guard(api, capsys) -> None:
    code, _, err = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y", "--max-price", "1")
    assert code == 7 and "max-price" in err


# The price can rise between the list and the deploy: the answer of the server is what is charged.
def _dearer(api) -> None:
    api.on("POST", "/api/confidential/vm/deploy", body={"success": True, "workloadUid": "wrk-1", "hourlyPrice": 9.5,
                                                         "hardStopAt": "2026-10-27T15:00:00.000Z"})


UP_CAPPED = ("up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y", "--max-price", "4", "--json")


def test_up_releases_a_machine_charged_above_max_price(api, capsys) -> None:
    _dearer(api)
    api.on("DELETE", "/api/volt/pods/wrk-1", body={"success": True, "prepaidRefund": 9.49})
    code, out, _ = run(capsys, *UP_CAPPED)
    error = json.loads(out)["error"]
    assert code == 7 and error["code"] == "OVER_MAX_PRICE" and error["released"] is True and error["id"] == "wrk-1"
    assert "started at $9.50/h, above --max-price 4" in error["message"] and "released" in error["message"]
    assert "$9.49" in error["message"] and len(api.sent("DELETE", "/api/volt/pods/wrk-1")) == 1
    assert vgpu_mod.NameStore().load() == {}


def test_up_says_when_the_machine_above_max_price_could_not_be_released(api, capsys) -> None:
    _dearer(api)
    api.on("DELETE", "/api/volt/pods/wrk-1", status=502, body={"error": "upstream"})
    code, out, _ = run(capsys, *UP_CAPPED)
    error = json.loads(out)["error"]
    assert code == 1 and error["code"] == "OVER_MAX_PRICE_NOT_RELEASED" and error["released"] is False
    assert "vgpu rm x -y" in error["message"] and "billed" in error["message"]
    assert vgpu_mod.NameStore().load()["x"]["id"] == "wrk-1"  # so that `vgpu rm x` finds it


def test_up_at_the_price_listed_is_kept(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    code, out, _ = run(capsys, *UP_CAPPED[:-3], "--max-price", "3.8", "--no-wait", "--json")
    assert code == 0 and "stop_note" not in json.loads(out)
    assert api.sent("DELETE", "/api/volt/pods/wrk-1") == []


def test_up_gives_the_stop_time_of_the_server(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    code, out, _ = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y", "--no-wait")
    assert code == 0 and "stops at 2026-10-27T15:00:00.000Z" in out and "stops after" not in out


def test_up_warns_when_the_server_gives_no_stop_time(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", body={"success": True, "workloadUid": "wrk-1", "hourlyPrice": 3.8,
                                                         "hardStopAt": None, "hardStopRequested": True})
    args = ("up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y")
    code, out, _ = run(capsys, *args, "--no-wait")
    assert code == 0 and "stop time not confirmed" in out and "vgpu rm x -y" in out and "stops a" not in out
    # Once waited for, the list of machines can carry the time: it is then the one shown.
    api.on("GET", "/api/volt/pods", body=[])
    vgpu_mod.NameStore().remove_id("wrk-1")
    listed = {**VM_LISTED, "hardstop_at": "2026-10-27T15:01:00.000Z"}
    api.on("GET", "/api/volt/pods", body=[listed])
    code, out, _ = run(capsys, *args, "--json")
    assert code == 0 and json.loads(out)["hard_stop_at"] == "2026-10-27T15:01:00.000Z" and "stop_note" not in json.loads(out)


def test_up_budget_exceeded_is_exit_6_with_code(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", status=402, body={
        "success": False, "error": "API_KEY_BUDGET_EXCEEDED", "message": "This API key reached its daily budget of $20.00",
        "window": "daily", "budget_usd": 20, "spent_usd": 19, "requested_usd": 3.8, "charged": False})
    code, out, _ = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y", "--json")
    assert code == 6
    err = json.loads(out)["error"]
    assert err["code"] == "API_KEY_BUDGET_EXCEEDED" and err["exit_code"] == 6 and err["charged"] is False


def test_up_scope_missing_is_exit_4(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", status=403,
           body={"success": False, "error": "API_KEY_SCOPE_MISSING", "required_scope": "rent"})
    code, out, _ = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y", "--json")
    assert code == 4 and json.loads(out)["error"]["code"] == "API_KEY_SCOPE_MISSING"


def test_up_timeout_never_retries(api, capsys) -> None:
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)
    api.on("POST", "/api/confidential/vm/deploy", handler=boom)
    code, _, err = run(capsys, "up", "rtx6000b-small", "--name", "x", "--ttl", "1h", "-y")
    assert code == 1 and "vgpu ps" in err
    assert len(api.sent("POST", "/api/confidential/vm/deploy")) == 1


def test_no_key_is_exit_3(api, capsys, monkeypatch) -> None:
    monkeypatch.delenv("VOLT_API_KEY")
    assert run(capsys, "ps")[0] == 3


def test_invalid_key_is_exit_3(api, capsys) -> None:
    api.on("GET", "/api/volt/pods", status=401, body={"success": False, "error": "Invalid API key"})
    assert run(capsys, "ps")[0] == 3


# ------------------------------------------------------------------ ps / exec / scp / rm

def test_ps_shows_local_names(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    run(capsys, "up", "rtx6000b-small", "--name", "train1", "--ttl", "1h", "-y", "--json")
    code, out, _ = run(capsys, "ps", "--json")
    rows = json.loads(out)
    assert code == 0 and rows[0]["name"] == "train1" and rows[0]["id"] == "wrk-1" and rows[0]["ssh_ready"] is True


def test_exec_runs_ssh_with_a_list_and_returns_the_remote_code(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    fake = FakeRun(codes=[3])
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    code, _, _ = run(capsys, "exec", "wrk-1", "nvidia-smi && echo $HOME")
    assert code == 3
    argv = fake.calls[0]
    assert argv[0] == "ssh" and argv[-2:] == ["ubuntu@203.0.113.7", "nvidia-smi && echo $HOME"]


# An option this version does not know. On 6 December 2026 it was -i: 2.0.4 said "not ready" and `up` waited 15 billed minutes.
REFUSED = {**VM_LISTED, "ssh_command": "ssh -o NewOption=yes ubuntu@203.0.113.7 -p 30022"}


def test_up_stops_waiting_when_the_ssh_command_is_refused(api, capsys) -> None:
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    api.on("GET", "/api/volt/pods", body=[REFUSED])
    args = ("up", "rtx6000b-small", "--ttl", "1h", "-y", "--name")
    code, out, _ = run(capsys, *args, "train1", "--json")
    data = json.loads(out)
    assert code == 0 and data["id"] == "wrk-1" and data["ssh_ready"] is False and data["ssh"] is None and data["status"] == "RUNNING"
    assert "pip install -U voltagegpu-cli" in data["note"] and "NewOption" not in out
    assert len(api.sent("GET", "/api/volt/pods")) == 1  # waiting longer would not change the command, and is billed
    human = run(capsys, *args, "train2")[1]
    assert "pip install -U voltagegpu-cli" in human and "Not reachable yet" not in human


def test_exec_and_ps_say_to_update_when_the_ssh_command_is_refused(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/pods", body=[REFUSED])
    monkeypatch.setattr(vgpu_mod, "_run", lambda *a, **k: pytest.fail("ssh must not run"))
    code, _, err = run(capsys, "exec", "wrk-1", "true")
    assert code == 1 and "pip install -U voltagegpu-cli" in err and "not reachable" not in err
    assert json.loads(run(capsys, "ps", "--json")[1])[0]["ssh_command_rejected"] is True
    assert "update voltagegpu-cli" in run(capsys, "ps")[1]


def test_a_refused_sandbox_command_is_said_too(api, capsys) -> None:
    api.on("GET", "/api/volt/sandboxes", body={"sandboxes": [{**BOX_LISTED, "sshCommand": "ssh -J hop root@198.51.100.4"}]})
    code, _, err = run(capsys, "exec", "b1", "true")
    assert code == 1 and "pip install -U voltagegpu-cli" in err


@pytest.mark.parametrize("command", [VM_SSH, "ssh -p 30022 ubuntu@203.0.113.7"])
def test_both_forms_of_the_command_open_the_same_machine(api, capsys, monkeypatch, command) -> None:
    # With the key file named (since December 2026) and without it, as versions 1.3.0 to 2.0.4 receive it.
    api.on("GET", "/api/volt/pods", body=[{**VM_LISTED, "ssh_command": command}])
    fake = FakeRun()
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    assert run(capsys, "exec", "wrk-1", "true")[0] == 0
    assert fake.calls[0][:3] == ["ssh", "-p", "30022"] and fake.calls[0][-2:] == ["ubuntu@203.0.113.7", "true"]


def test_a_sandbox_opens_too(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/sandboxes", body={"sandboxes": [BOX_LISTED]})
    fake = FakeRun()
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    assert run(capsys, "exec", "b1", "true")[0] == 0
    assert fake.calls[0][:3] == ["ssh", "-p", "2201"] and fake.calls[0][-2] == "root@198.51.100.4"


def given_keys(argv: List[str]) -> List[str]:
    return [Path(argv[i + 1]).name for i, a in enumerate(argv) if a == "-i"]


@pytest.fixture
def home_with_two_keys(tmp_path) -> Path:
    (tmp_path / ".ssh").mkdir()
    for name in ("voltagegpu_ed25519", "id_ed25519"):
        (tmp_path / ".ssh" / name).write_text("key")
    return tmp_path


def test_exec_and_scp_offer_the_key_of_the_site_then_those_of_ssh(api, capsys, monkeypatch, home_with_two_keys) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    fake = FakeRun()
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    run(capsys, "exec", "wrk-1", "true")
    run(capsys, "scp", "wrk-1", "out.txt", "out.txt")
    assert [given_keys(c) for c in fake.calls] == [["voltagegpu_ed25519", "id_ed25519"]] * 2


def test_a_key_named_by_the_user_is_the_only_one_given(api, capsys, monkeypatch, home_with_two_keys) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    fake = FakeRun()
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    run(capsys, "exec", "-i", "work_key", "wrk-1", "true")
    monkeypatch.setenv("VGPU_SSH_KEY", "agent_key")
    run(capsys, "exec", "wrk-1", "true")
    run(capsys, "exec", "-i", "work_key", "wrk-1", "true")
    assert [given_keys(c) for c in fake.calls] == [["work_key"], ["agent_key"], ["work_key"]]


def test_exec_detached_prints_pid_and_log(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun())
    code, out, _ = run(capsys, "exec", "wrk-1", "-d", "python train.py", "--json")
    data = json.loads(out)
    assert code == 0 and data["pid"] == 4242 and data["log"].startswith("~/.vgpu/")


def test_exec_unknown_machine_is_exit_5(api, capsys, monkeypatch) -> None:
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun())
    assert run(capsys, "exec", "ghost", "true")[0] == 5


def test_exec_not_reachable_yet_is_exit_7(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/pods", body=[{**VM_LISTED, "ssh_ready": False, "ssh_command": None, "provider_status": "provisioning"}])
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun())
    assert run(capsys, "exec", "wrk-1", "true")[0] == 7


def test_scp_downloads(api, capsys, monkeypatch) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    fake = FakeRun()
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    assert run(capsys, "scp", "wrk-1", "/tmp/out.txt", "out.txt")[0] == 0
    assert fake.calls[0][-2:] == ["ubuntu@203.0.113.7:/tmp/out.txt", "out.txt"]
    assert run(capsys, "scp", "wrk-1", "/tmp/a;id", "x")[0] == 2


def test_rm_requires_yes_then_releases(api, capsys) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    api.on("DELETE", "/api/volt/pods/wrk-1", body={"success": True})
    assert run(capsys, "rm", "wrk-1")[0] == 2
    assert api.sent("DELETE", "/api/volt/pods/wrk-1") == []
    code, out, _ = run(capsys, "rm", "wrk-1", "-y", "--json")
    assert code == 0 and json.loads(out)["released"] is True


def test_rm_sandbox_uses_its_endpoint(api, capsys) -> None:
    api.on("GET", "/api/volt/pods", body=[])
    api.on("GET", "/api/volt/sandboxes", body={"sandboxes": [BOX_LISTED]})
    api.on("DELETE", "/api/volt/sandboxes/sbx-row", body={"success": True})
    assert run(capsys, "rm", "b1", "-y")[0] == 0
    assert len(api.sent("DELETE", "/api/volt/sandboxes/sbx-row")) == 1


# ------------------------------------------------------------------ attest

def test_attest_refuses_a_machine_without_attestation(api, capsys) -> None:
    api.on("GET", "/api/volt/pods", body=[{"id": "pod-9", "status": "RUNNING", "provider": "standard", "confidential_compute": False,
                                          "ssh_command": "ssh root@198.51.100.9 -p 40400", "hourly_price": 0.59}])
    code, _, err = run(capsys, "attest", "pod-9")
    assert code == 2 and "no tenant attestation" in err


GOOD = "627ba9c51d4719038e917c7431675b183ac576c819d712178dc8a100f4409a45"  # the challenge of the fixture bundle


def scp_real_bundle(tmp_path: Path) -> Callable[[List[str]], None]:
    """FakeRun hook: `scp` writes the archive of the real bundle of tests/fixtures (2026-10-09)."""
    fixtures = Path(__file__).parent / "fixtures"

    def on_call(argv: List[str]) -> None:
        if argv[0] == "scp":
            files = {n: (fixtures / n).read_bytes() for n in ("manifest.json", "bundle.json")}
            sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in files.items()).encode()
            src = tmp_path / "src"
            src.mkdir(exist_ok=True)
            for n, d in {**files, "SHA256SUMS": sums}.items():
                (src / n).write_bytes(d)
            with tarfile.open(argv[-1], "w:gz") as tar:
                for n in ("manifest.json", "bundle.json", "SHA256SUMS"):
                    tar.add(src / n, arcname=n)

    return on_call


def test_attest_gpu_end_to_end_with_a_real_bundle(api, capsys, monkeypatch, tmp_path, on_bundle_day) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    monkeypatch.setattr(vgpu_mod.attest, "new_challenge", lambda kind: GOOD)
    fake = FakeRun(on_call=scp_real_bundle(tmp_path))
    monkeypatch.setattr(vgpu_mod, "_run", fake)
    code, out, _ = run(capsys, "attest", "wrk-1", "--offline", "--accept-offline-tcb", "--out", str(tmp_path / "proof"), "--json")
    data = json.loads(out)
    assert code == 0 and data["verified"] is True and data["challenge"] == GOOD and data["tee"] == "Intel TDX"
    assert data["limits"] == []
    assert fake.calls[0][-1] == f"CHALLENGE={GOOD} bash -s"
    assert fake.inputs[0].startswith(b"#!/usr/bin/env bash")  # the embedded script goes on stdin
    assert fake.calls[1][-2] == "ubuntu@203.0.113.7:/tmp/proofs.tgz"


def test_attest_gpu_offline_names_its_limit_and_exits_10(api, capsys, monkeypatch, tmp_path, on_bundle_day) -> None:
    # voltage-verify 0.3.0: offline, VERIFIED with a limit, exit 10 like its own 3. 0.2.x: no limit, exit 0 as before.
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    monkeypatch.setattr(vgpu_mod.attest, "new_challenge", lambda kind: GOOD)
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun(on_call=scp_real_bundle(tmp_path)))
    limited = names_offline_limit()
    code, out, _ = run(capsys, "attest", "wrk-1", "--offline", "--out", str(tmp_path / "json"), "--json")
    data = json.loads(out)
    assert data["status"] == "VERIFIED" and data["verified"] is True and data["failed"] == []
    assert (code, data["limits"]) == ((10, [OFFLINE_LIMIT]) if limited else (0, []))
    code, out, _ = run(capsys, "attest", "wrk-1", "--offline", "--out", str(tmp_path / "human"))
    assert code == (10 if limited else 0) and out.startswith(f"VERIFIED: Intel TDX + NVIDIA GPU, challenge {GOOD[:16]}...")
    assert (OFFLINE_LIMIT in out and "--accept-offline-tcb" in out) is limited


def test_attest_says_when_the_gpu_is_not_the_one_ordered(api, capsys, monkeypatch, tmp_path, on_bundle_day) -> None:
    monkeypatch.setattr(vgpu_mod.attest, "new_challenge", lambda kind: GOOD)
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun(on_call=scp_real_bundle(tmp_path)))
    args = ("attest", "wrk-1", "--offline", "--accept-offline-tcb", "--out")
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    code, out, _ = run(capsys, *args, str(tmp_path / "same"))
    assert code == 0 and "ordered rtx6000b-small, NVIDIA signed 1x GB20X" in out
    api.on("GET", "/api/volt/pods", body=[{**VM_LISTED, "resource_name": "h100-small"}])
    code, out, _ = run(capsys, *args, str(tmp_path / "other"))
    assert code == 8 and out.startswith("NOT_VERIFIED") and "failed: gpu.ordered" in out
    assert "ordered h100-small (1x GH100), NVIDIA signed 1x GB20X" in out and len(out.splitlines()) == 1


@pytest.mark.parametrize("command", [("config",), ("machines", "--standard"), ("balance",), ("pods", "list")])
def test_no_key_is_exit_3_for_every_command(monkeypatch, tmp_path, capsys, command) -> None:
    from volt.cli.main import main as long_main
    for name in ("VOLT_API_KEY", "VOLTAGEGPU_API_KEY", "VOLT_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    with pytest.raises(SystemExit) as long_exit:
        long_main(list(command))
    assert "voltagegpu login" in capsys.readouterr().err
    with pytest.raises(SystemExit) as short_exit:
        vgpu_mod.main(["ls"])
    assert (long_exit.value.code, short_exit.value.code) == (3, 3)
    monkeypatch.setenv("VOLT_API_KEY", "volt_x")  # malformed: the same code
    with pytest.raises(SystemExit) as malformed:
        long_main(list(command))
    assert malformed.value.code == 3
    capsys.readouterr()
    monkeypatch.setenv("VOLT_BASE_URL", "http://voltagegpu.com")  # not about the key: a usage error, as before
    monkeypatch.setenv("VOLT_API_KEY", "volt_" + "a" * 32 + "_" + "b" * 32)
    with pytest.raises(SystemExit) as unsafe:
        long_main(["balance"])
    assert unsafe.value.code == 2


def test_attest_wrong_challenge_is_exit_8(api, capsys, monkeypatch, tmp_path, on_bundle_day) -> None:
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun(on_call=scp_real_bundle(tmp_path)))
    code, out, _ = run(capsys, "attest", "wrk-1", "--offline", "--out", str(tmp_path / "proof"), "--json")
    data = json.loads(out)
    assert code == 8 and data["verified"] is False and data["failed"] == ["manifest.challenge"]


def test_attest_exit_codes_with_a_verifier_that_names_limits(api, capsys, monkeypatch, tmp_path) -> None:
    # Whatever voltage-verify is installed: 10 for VERIFIED with a limit, 0 once accepted or online, 8 kept for a failure.
    api.on("GET", "/api/volt/pods", body=[VM_LISTED])
    monkeypatch.setattr(vgpu_mod.attest, "new_challenge", lambda kind: GOOD)
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun(on_call=scp_real_bundle(tmp_path)))
    failing: List[Any] = []

    def verify_bundle(bundle, *, expected_challenge=None, online=True, accept_offline_tcb=False):
        return SimpleNamespace(checks=failing, facts={}, limits=[] if online or accept_offline_tcb else [OFFLINE_LIMIT])

    monkeypatch.setattr("voltage_verify.verify.verify_bundle", verify_bundle)
    runs = iter(range(10))

    def attest_(*args: str) -> tuple[int, str, str]:
        return run(capsys, "attest", "wrk-1", "--out", str(tmp_path / f"p{next(runs)}"), *args)

    assert attest_("--offline")[0] == 10
    assert attest_("--offline", "--accept-offline-tcb")[0] == 0
    assert attest_()[0] == 0
    failing.append(SimpleNamespace(name="tdx.tcb", ok=False, detail="platform TCB OutOfDate", required=True))
    code, out, _ = attest_("--offline")
    assert code == 8 and out.startswith("NOT_VERIFIED: Intel TDX, challenge") and "limit" not in out


def test_attest_passes_accept_offline_tcb_and_names_the_limit(api, capsys, monkeypatch) -> None:
    data = {"name": "job1", "id": "wrk-1", "verified": True, "status": "VERIFIED", "tee": "Intel TDX", "challenge": "ab" * 32,
            "failed": [], "limits": [OFFLINE_LIMIT], "checks": [{"name": "nvidia.policy", "ok": True}]}
    seen: dict = {}

    def fake_attest(client, ref, **kwargs):
        seen.update(kwargs)
        return data, 10

    monkeypatch.setattr(vgpu_mod, "attest_machine", fake_attest)
    code, out, _ = run(capsys, "attest", "job1", "--offline")
    assert code == 10 and seen["offline"] is True and seen["accept_offline_tcb"] is False
    assert out.startswith("VERIFIED: Intel TDX + NVIDIA GPU, challenge") and f"(limit: {OFFLINE_LIMIT};" in out
    assert run(capsys, "attest", "job1", "--offline", "--accept-offline-tcb")[0] == 10  # the code is attest_machine's
    assert seen["accept_offline_tcb"] is True


def test_attest_help_names_the_offline_limit(capsys) -> None:
    code, out, _ = run(capsys, "attest", "--help")
    text = " ".join(out.split())
    assert code == 0 and "--accept-offline-tcb" in text and "exit 10" in text


def test_attest_script_failure_in_the_vm_is_exit_8(api, capsys, monkeypatch, tmp_path) -> None:
    api.on("GET", "/api/volt/pods", body=[CPU_LISTED])
    monkeypatch.setattr(vgpu_mod, "_run", FakeRun(codes=[3]))
    code, out, _ = run(capsys, "attest", "wrk-2", "--out", str(tmp_path / "p"), "--json")
    assert code == 8 and json.loads(out)["status"] == "NOT_VERIFIED"


# ------------------------------------------------------------------ whoami

def test_whoami_masks_the_key(api, capsys) -> None:
    api.on("GET", "/api/volt/whoami", body={"success": True, "key": {"name": "agent", "scopes": ["read", "rent"], "pod_visibility": "own",
                                                                    "budgets_usd": {"daily": 20}, "spent_usd": {"daily": 1.5}},
                                           "balance": 42.0, "currency": "USD"})
    code, out, err = run(capsys, "whoami", "--json")
    data = json.loads(out)
    assert code == 0 and data["key"]["masked"] == "volt_****" + TEST_KEY[-4:] and data["key"]["scopes"] == ["read", "rent"]
    assert TEST_KEY not in out + err


def test_exit_codes_are_documented() -> None:
    assert vgpu_mod.EXIT_CODES == {0: "ok", 1: "error", 2: "usage", 3: "api key missing, malformed or refused", 4: "api key scope missing",
                                   5: "not found", 6: "balance or api key budget exceeded (402)", 7: "unavailable, sold out or over --max-price",
                                   8: "attestation failed", 9: "attestation incomplete or local tool missing",
                                   10: "attestation verified with a limit (offline TCB)"}


def test_attest_cpu_in_vm_exit_code_is_named(api, capsys, monkeypatch, tmp_path) -> None:
    api.on("GET", "/api/volt/pods", body=[CPU_LISTED])
    for rc, name in ((4, "report.debug"), (5, "report.vmpl"), (6, "amd.ark"), (7, "report.request")):
        monkeypatch.setattr(vgpu_mod, "_run", FakeRun(codes=[rc]))
        code, out, _ = run(capsys, "attest", "wrk-2", "--out", str(tmp_path / f"p{rc}"), "--json")
        assert code == 8 and json.loads(out)["failed"] == [name]


def test_attest_cpu_names_the_vmpl_level(api, capsys, monkeypatch, tmp_path) -> None:
    # 2026-10-27: SNP_VMPL is always sent (0 by default, or --vmpl), never left to snpguest's default (1).
    api.on("GET", "/api/volt/pods", body=[CPU_LISTED])
    ch = "cd" * 64
    monkeypatch.setattr(vgpu_mod.attest, "new_challenge", lambda kind: ch)
    for args, level in (((), 0), (("--vmpl", "1"), 1)):
        fake = FakeRun(codes=[3])
        monkeypatch.setattr(vgpu_mod, "_run", fake)
        code, out, _ = run(capsys, "attest", "wrk-2", *args, "--out", str(tmp_path / f"v{level}"), "--json")
        assert code == 8 and fake.calls[0][-1] == f"CHALLENGE={ch} SNP_VMPL={level} bash -s"
        assert f"SNP_VMPL={level}" in json.loads(out)["detail"]
    assert run(capsys, "attest", "wrk-2", "--vmpl", "4", "--out", str(tmp_path / "v4"))[0] == 2


def test_attest_human_output_reports_the_vmpl_fallback(api, capsys, monkeypatch) -> None:
    data = {"name": "c1", "id": "wrk-2", "verified": True, "status": "VERIFIED", "tee": "AMD SEV-SNP", "challenge": "ab" * 64,
            "failed": [], "facts": {"vmpl": 1, "vmpl_requested": 0, "vmpl_fallback": True}}
    seen: dict = {}

    def fake_attest(client, ref, **kwargs):
        seen.update(kwargs)
        return data, 0

    monkeypatch.setattr(vgpu_mod, "attest_machine", fake_attest)
    code, out, _ = run(capsys, "attest", "wrk-2")
    assert code == 0 and "VMPL 0 refused" in out and "not at VMPL 0" in out
    assert seen["vmpl"] == 0


# ------------------------------------------------------------------ own keys (API since fbadd6ac)

OWN_REFUSAL = {"success": False, "error": "API_KEY_ACCOUNT_RESOURCE", "message": "This key only sees its own machines."}


def test_own_key_cannot_list_ssh_keys_sandbox_needs_ssh_key_id(api, capsys) -> None:
    api.on("GET", "/api/volt/ssh-keys", status=403, body=OWN_REFUSAL)
    api.on("POST", "/api/volt/sandboxes", body={"success": True, "podId": "sbx-row", "hourlyPrice": 0.09})
    code, out, _ = run(capsys, "up", "sandbox-small", "--name", "b1", "--ttl", "2h", "-y", "--no-wait", "--json")
    assert code == 4 and json.loads(out)["error"]["code"] == "API_KEY_ACCOUNT_RESOURCE"
    assert api.sent("POST", "/api/volt/sandboxes") == []
    code, _, _ = run(capsys, "up", "sandbox-small", "--name", "b1", "--ttl", "2h", "-y", "--no-wait", "--json", "--ssh-key-id", "key_9")
    assert code == 0 and api.json_of("POST", "/api/volt/sandboxes")["sshKeyIds"] == ["key_9"]


def test_vm_deploy_never_reads_ssh_keys(api, capsys) -> None:
    api.on("GET", "/api/volt/ssh-keys", status=403, body=OWN_REFUSAL)
    api.on("POST", "/api/confidential/vm/deploy", handler=vm_deploy)
    assert run(capsys, "up", "rtx6000b-small", "--name", "v1", "--ttl", "1h", "-y", "--no-wait")[0] == 0
    assert api.sent("GET", "/api/volt/ssh-keys") == []


def test_whoami_with_hidden_balance(api, capsys) -> None:
    api.on("GET", "/api/volt/whoami", body={"success": True, "key": {"name": "agent", "scopes": ["read"]}, "balance": None,
                                           "balance_hidden": "This agent key cannot read the account balance (billing scope, full keys only)."})
    code, out, _ = run(capsys, "whoami", "--json")
    data = json.loads(out)
    assert code == 0 and data["balance"] is None and data["balance_hidden"].startswith("This agent key")
    code, out, _ = run(capsys, "whoami")
    assert code == 0 and "hidden" in out


# ------------------------------------------------------------------ 2.0.1 (end-to-end agent test of 27/10/2026)


def test_whoami_rounds_spend_to_cents_for_humans(api, capsys) -> None:
    api.on("GET", "/api/volt/whoami", body={"success": True, "key": {"name": "agent", "scopes": ["read"], "budgets_usd": {"daily": 20},
                                                                    "spent_usd": {"daily": 0.18999999999999995, "monthly": None}},
                                           "balance": None, "balance_hidden": "hidden"})
    code, out, _ = run(capsys, "whoami")
    assert code == 0 and '"daily": 0.19' in out and "0.18999" not in out
    code, out, _ = run(capsys, "whoami", "--json")
    assert json.loads(out)["key"]["spent_usd"]["daily"] == 0.18999999999999995


def test_attest_human_output_names_the_gpu_when_its_checks_passed(api, capsys, monkeypatch) -> None:
    data = {"name": "job1", "id": "wrk-1", "verified": True, "status": "VERIFIED", "tee": "Intel TDX", "challenge": "ab" * 32,
            "failed": [], "checks": [{"name": "tdx.signature", "ok": True}, {"name": "nvidia.policy", "ok": True}]}
    monkeypatch.setattr(vgpu_mod, "attest_machine", lambda client, ref, **kwargs: (data, 0))
    code, out, _ = run(capsys, "attest", "job1")
    assert code == 0 and out.startswith("VERIFIED: Intel TDX + NVIDIA GPU, challenge")


def test_attest_human_output_keeps_the_tee_alone_without_gpu_checks(api, capsys, monkeypatch) -> None:
    data = {"name": "c1", "id": "wrk-2", "verified": True, "status": "VERIFIED", "tee": "AMD SEV-SNP", "challenge": "ab" * 64,
            "failed": [], "checks": [{"name": "snp.report", "ok": True}]}
    monkeypatch.setattr(vgpu_mod, "attest_machine", lambda client, ref, **kwargs: (data, 0))
    code, out, _ = run(capsys, "attest", "c1")
    assert code == 0 and out.startswith("VERIFIED: AMD SEV-SNP, challenge") and "NVIDIA" not in out
