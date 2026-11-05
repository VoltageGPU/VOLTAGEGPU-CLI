import pytest

from volt.sdk.errors import ApiError, scrub
from volt.sdk.models import Balance, DeployResult, Machine, Pod, SshKey, clean_gpu_name

from .conftest import ADJECTIVE_STEM, CONFIDENTIAL_MACHINES, SSH_KEYS, STANDARD_MACHINES, STANDARD_POD, SUPPLIER_NAMES, VM_POD


def test_standard_machine():
    m = Machine.from_api(STANDARD_MACHINES[0])
    assert (m.id, m.kind, m.gpu_type, m.gpu_count, m.price_per_hour) == (
        "a292aae7-2767-44b0-803b-12cc3ab47012", "standard", "RTX A5000", 2, 0.59)
    assert m.location == "Oakton, US" and not m.confidential
    assert Machine.from_api(STANDARD_MACHINES[2]).location is None


def test_confidential_tier_units_are_converted():
    m = Machine.from_api(CONFIDENTIAL_MACHINES[0])
    assert (m.id, m.kind, m.gpu_type, m.vcpu, m.ram_gb, m.available) == ("h100-small", "confidential", "H100", 12, 175, 8)
    assert m.name == "NVIDIA H100 - Small" and m.confidential


def test_gpu_names():
    assert clean_gpu_name("NVIDIA-H100") == "H100"
    assert clean_gpu_name("NVIDIA GeForce RTX 3090") == "GeForce RTX 3090"
    assert clean_gpu_name(None) == "GPU"


def test_pods():
    std = Pod.from_api(STANDARD_POD)
    assert std.kind == "standard" and std.reachable and std.gpu_type == "RTX A5000"
    vm = Pod.from_api(VM_POD)
    assert vm.confidential and vm.reachable and vm.resource_name == "rtx6000b-small"
    booting = Pod.from_api({**VM_POD, "ssh_ready": False})
    assert not booting.reachable


def test_deploy_result_shapes():
    std = DeployResult.from_api({"success": True, "pod": {"id": "p", "provider": "standard", "hourly_price": 0.7, "prepaid_amount": 0.7}})
    assert std.kind == "standard" and std.prepaid_amount == 0.7
    vm = DeployResult.from_api({"success": True, "podId": "row", "workloadUid": "wrk", "hourlyPrice": 3.8, "sudoPassword": None})
    assert vm.kind == "confidential" and vm.pod_id == "wrk" and vm.sudo_password is None


def test_ssh_key_summary_and_balance():
    key = SshKey.from_api(SSH_KEYS[0])
    assert key.summary.startswith("ssh-ed25519 ...") and key.id == "key_1"
    assert Balance.from_api({"balance": "12.5", "activePods": 1}).active_pods == 1


def test_scrub_removes_internal_supplier_names():
    # The second name is also the end of the first one: both are masked, but only as whole words.
    whole, tail, other = SUPPLIER_NAMES[0], SUPPLIER_NAMES[1], SUPPLIER_NAMES[3]
    text = scrub(f"Error from {tail.title()}: {other} rejected the {ADJECTIVE_STEM}zed request ({whole})")
    assert text == "Error from provider: provider rejected the request (provider)"
    assert scrub(f"He{tail} cooling") == f"He{tail} cooling"


# Numbered ids: a test id must not spell the name either (CI logs are public).
@pytest.mark.parametrize("name", SUPPLIER_NAMES, ids=[f"name{i}" for i in range(len(SUPPLIER_NAMES))])
def test_scrub_masks_each_name_in_any_case(name):
    assert scrub(f"{name.upper()} timed out, {name.title()} too") == "provider timed out, provider too"


@pytest.mark.parametrize("ending", ["sed", "zed"])
def test_scrub_drops_the_adjective_in_both_spellings(ending):
    assert scrub(f"the {ADJECTIVE_STEM.upper()}{ending} network is busy") == "the network is busy"


def test_api_error_messages_are_scrubbed():
    err = ApiError.from_response(502, {"error": f"{SUPPLIER_NAMES[3].title()} said no"})
    assert str(err) == "provider said no"
