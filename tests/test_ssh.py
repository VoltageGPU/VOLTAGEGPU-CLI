import shutil
import subprocess
from pathlib import Path

import pytest

from volt.sdk.ssh import SshTarget, UnsafeSshCommand, parse_ssh_command, safe_ssh_command

SITE_KEY = "~/.ssh/voltagegpu_ed25519"
# What the API answers for a VM since 6 December 2026, and for a sandbox since 7 December.
VM_COMMAND = "ssh -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.7 -p 30022"
STANDARD_COMMAND = "ssh root@147.135.114.178 -p 40400"  # a standard pod: no key file named


@pytest.mark.parametrize(
    "command, expected",
    [
        ("ssh root@147.135.114.178 -p 40400", SshTarget("root", "147.135.114.178", 40400)),  # standard pod
        ("ssh -p 30022 ubuntu@203.0.113.7", SshTarget("ubuntu", "203.0.113.7", 30022)),  # Confidential VM
        ("ssh wrk-abc123@ssh.voltagegpu.com", SshTarget("wrk-abc123", "ssh.voltagegpu.com", 22)),
        ("  ssh   root@host.example   ", SshTarget("root", "host.example", 22)),
        (VM_COMMAND, SshTarget("ubuntu", "203.0.113.7", 30022, SITE_KEY)),
        ("ssh -i ~/.ssh/voltagegpu_rsa root@203.0.113.8 -p 2201", SshTarget("root", "203.0.113.8", 2201, "~/.ssh/voltagegpu_rsa")),
        ("ssh -p 30022 -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.7", SshTarget("ubuntu", "203.0.113.7", 30022, SITE_KEY)),
    ],
)
def test_parses_the_shapes_the_api_returns(command, expected):
    assert parse_ssh_command(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "ssh -o ProxyCommand=calc.exe root@1.2.3.4",
        "ssh -oProxyCommand=sh root@1.2.3.4",
        "ssh -o LocalCommand=id -o PermitLocalCommand=yes root@1.2.3.4",
        "ssh root@1.2.3.4; rm -rf ~",
        "ssh root@1.2.3.4 && curl evil",
        "ssh root@$(id).example",
        "ssh root@`id`",
        "ssh root@1.2.3.4 | sh",
        "ssh root@1.2.3.4 whoami",
        "ssh root@1.2.3.4 -p 0",
        "ssh root@1.2.3.4 -p 70000",
        "ssh root@1.2.3.4 -p 22 -p 23",
        "ssh -p abc root@1.2.3.4",
        "ssh -- -oProxyCommand=x@h",
        "ssh 'ro ot'@1.2.3.4",
        "ssh root@-evil.example",
        "ssh root@host@other",
        "ssh 1.2.3.4",
        "scp root@1.2.3.4",
        "",
        "ssh root@1.2.3.4\nrm -rf /",
        "ssh " + "a" * 600 + "@h",
        "ssh root@1.2.3.4 -i",
        "ssh -i ~/.ssh/a -i ~/.ssh/b root@1.2.3.4",
        "ssh -i -oProxyCommand=calc.exe root@1.2.3.4",
        "ssh -i ~/.ssh/a -o ProxyCommand=calc.exe root@1.2.3.4",
        "ssh -i~/.ssh/a root@1.2.3.4",
    ],
)
def test_refuses_anything_else(command):
    with pytest.raises(UnsafeSshCommand):
        parse_ssh_command(command)


def test_argv_ends_options_before_the_destination():
    target = SshTarget("root", "1.2.3.4", 40400)
    argv = target.argv(identity_file="~/.ssh/key", remote_command=["nvidia-smi", "-L"], options=["StrictHostKeyChecking=accept-new"])
    assert argv == ["ssh", "-p", "40400", "-i", "~/.ssh/key", "-o", "StrictHostKeyChecking=accept-new",
                    "--", "root@1.2.3.4", "nvidia-smi", "-L"]


def test_display_is_shell_quoted():
    assert SshTarget("ubuntu", "203.0.113.7", 30022).display("my key") == "ssh -p 30022 -i 'my key' ubuntu@203.0.113.7"


@pytest.mark.parametrize(
    "path",
    ["/etc/shadow", "../id_rsa", "~/.ssh/../secret", "~/.ssh/voltagegpu/../id_rsa", "~/.ssh/.hidden", "~/.ssh/id_ed25519",
     "~/voltagegpu_ed25519", "C:/Users/me/voltagegpu_ed25519", "//evil.example/share/voltagegpu_ed25519", "'~/.ssh/voltagegpu key'"],
)
def test_a_key_file_of_another_form_is_dropped_and_the_machine_still_opens(path):
    # The file comes from the network and is only a hint: the address decides, and ssh falls back on its own keys.
    assert parse_ssh_command(f"ssh -i {path} ubuntu@203.0.113.7 -p 30022") == SshTarget("ubuntu", "203.0.113.7", 30022)


def test_an_answer_cannot_make_ssh_offer_another_key_of_the_user(tmp_path):
    # ~/.ssh also holds the keys of other services: only a file named after this site is taken from the API.
    target = parse_ssh_command("ssh -i ~/.ssh/github_prod root@203.0.113.9")
    assert [Path(k).name for k in target.identities(None, _home(tmp_path, "github_prod", "voltagegpu_ed25519"))] == ["voltagegpu_ed25519"]
    assert "github_prod" not in target.display()


def test_the_command_shown_keeps_the_key_file_and_reads_back():
    shown = safe_ssh_command(VM_COMMAND)
    assert shown == "ssh -p 30022 -i ~/.ssh/voltagegpu_ed25519 ubuntu@203.0.113.7"  # the ~ unquoted: a shell expands it
    assert parse_ssh_command(shown) == parse_ssh_command(VM_COMMAND)
    assert parse_ssh_command(VM_COMMAND).display("my key") == "ssh -p 30022 -i 'my key' ubuntu@203.0.113.7"


def _home(tmp_path: Path, *names: str) -> Path:
    (tmp_path / ".ssh").mkdir()
    for name in names:
        (tmp_path / ".ssh" / name).write_text("key")
    return tmp_path


def test_the_key_the_user_names_is_the_only_one(tmp_path):
    home = _home(tmp_path, "voltagegpu_ed25519", "id_ed25519")
    assert parse_ssh_command(VM_COMMAND).identities("work_key", home) == ["work_key"]


def test_no_key_named_the_one_of_the_site_comes_first_then_the_defaults_of_ssh(tmp_path):
    home = _home(tmp_path, "id_rsa", "id_ed25519", "voltagegpu_ed25519", "voltagegpu_ed25519.pub", "other")
    keys = [Path(k).name for k in parse_ssh_command(VM_COMMAND).identities(None, home)]
    assert keys == ["voltagegpu_ed25519", "id_rsa", "id_ed25519"]


@pytest.mark.parametrize("command", [VM_COMMAND, STANDARD_COMMAND])
def test_without_a_key_of_the_site_ssh_decides_alone(command, tmp_path):
    assert parse_ssh_command(command).identities(None, _home(tmp_path, "id_ed25519")) == []


def test_a_standard_pod_opens_with_the_key_of_the_site_although_the_api_names_none(tmp_path):
    home = _home(tmp_path, "voltagegpu_ed25519", "id_ed25519")
    keys = [Path(k).name for k in parse_ssh_command(STANDARD_COMMAND).identities(None, home)]
    assert keys == ["voltagegpu_ed25519", "id_ed25519"]


def test_the_rsa_key_of_a_browser_without_ed25519_is_found_too(tmp_path):
    keys = parse_ssh_command(VM_COMMAND).identities(None, _home(tmp_path, "voltagegpu_rsa"))
    assert [Path(k).name for k in keys] == ["voltagegpu_rsa"]


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs an OpenSSH client")
def test_openssh_reads_the_argv_and_keeps_every_key(tmp_path, monkeypatch):
    # ssh -G prints the configuration it would use and connects to nothing.
    home = _home(tmp_path, "voltagegpu_ed25519", "id_ed25519")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    argv = parse_ssh_command(VM_COMMAND).argv()
    out = subprocess.run([argv[0], "-G", "-F", "none", *argv[1:]], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    settings = [line.split(" ", 1) for line in out.stdout.splitlines() if " " in line]
    assert [Path(v).name for k, v in settings if k == "identityfile"] == ["voltagegpu_ed25519", "id_ed25519"]
    assert ["port", "30022"] in settings and ["user", "ubuntu"] in settings and ["hostname", "203.0.113.7"] in settings
