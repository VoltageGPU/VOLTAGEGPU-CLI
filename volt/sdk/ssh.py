"""Turn the ``ssh_command`` returned by the API into a safe ``ssh`` argv.

The command string comes from the network. Handing it to a shell, or passing
its tokens straight to ``ssh``, would let a tampered answer run code on the
user's machine (``-o ProxyCommand=...``, ``-o LocalCommand=...``, ``$(...)``).
So it is parsed into user, host, port and the name of this site's key file, each
checked against a strict pattern, and the argv is rebuilt from those values only.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
_IPV6_RE = re.compile(r"^\[?[0-9A-Fa-f:]{2,39}\]?$")
# Only a file named after this site: ~/.ssh also holds the user's keys for other services.
_KEY_FILE_RE = re.compile(r"^~/\.ssh/voltagegpu[A-Za-z0-9._-]{0,54}$")
# The file names voltagegpu.com gives to a key made there. ssh tries neither by itself.
_SITE_KEYS = ("voltagegpu_ed25519", "voltagegpu_rsa")
# What ssh tries when it is given no -i. The first -i switches them off.
_DEFAULT_KEYS = ("id_rsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk")


# Said when parse_ssh_command refuses the API's command. An old version is the likely cause: up to 2.0.4 none said so.
REJECTED_SSH = ("The API returned an SSH command that this version does not accept, so it is not shown or run. "
                "Update voltagegpu-cli (pip install -U voltagegpu-cli); if it comes back, write to contact@voltagegpu.com.")


class UnsafeSshCommand(ValueError):
    """The server-provided SSH command is not of the expected form."""


@dataclass(frozen=True)
class SshTarget:
    user: str
    host: str
    port: int = 22
    key_file: Optional[str] = None  # ~/.ssh/<name>, when the API names one

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"

    def identities(self, chosen: Optional[str] = None, home: Optional[Path] = None) -> List[str]:
        """The ``-i`` files to give ssh: the user's choice alone, or a key made on voltagegpu.com, then ssh's own.

        ssh does not try a key made on the site unless it is named, and forgets its default files as soon as
        one is: those that exist are named too, so an account with another key still gets in. Without a key of
        the site on this computer the list is empty, and ssh decides alone.
        """
        if chosen:
            return [chosen]
        folder = os.path.join(str(home) if home else os.path.expanduser("~"), ".ssh")
        return [os.path.join(folder, name) for name in self._key_names(folder)]

    def _key_names(self, folder: str) -> List[str]:
        def present(names: Sequence[str]) -> List[str]:
            return [name for name in names if os.path.isfile(os.path.join(folder, name))]

        site = present([*([self.key_file.rpartition("/")[2]] if self.key_file else []), *_SITE_KEYS])
        return list(dict.fromkeys(site + present(_DEFAULT_KEYS))) if site else []

    def argv(
        self,
        identity_file: Optional[str] = None,
        remote_command: Sequence[str] = (),
        options: Sequence[str] = (),
    ) -> List[str]:
        """``ssh -p PORT [-i KEY]... [-o OPT]... -- user@host [command...]``.

        ``options`` and ``remote_command`` come from the user's own command
        line, never from the API. ``--`` ends option parsing, so neither the
        destination nor the remote command can ever be read as an ssh option.
        """
        args = ["ssh", "-p", str(self.port)]
        for key in self.identities(identity_file):
            args += ["-i", key]
        for opt in options:
            args += ["-o", opt]
        args += ["--", self.destination]
        args += list(remote_command)
        return args

    def display(self, identity_file: Optional[str] = None, local_keys: bool = False) -> str:
        """The command as text, with the key file the API names or, with ``local_keys``, the ones ``argv`` finds here.

        These names are checked and stay unquoted: a shell only expands a bare ~, and ssh expands it too.
        """
        keys = [shlex.quote(identity_file)] if identity_file else []
        if not keys and local_keys:
            keys = [f"~/.ssh/{name}" for name in self._key_names(os.path.join(os.path.expanduser("~"), ".ssh"))]
        if not keys and self.key_file:
            keys = [self.key_file]
        return " ".join(["ssh", "-p", str(self.port), *(part for key in keys for part in ("-i", key)), shlex.quote(self.destination)])


def _valid_host(host: str) -> bool:
    return bool(_HOST_RE.fullmatch(host) or _IPV6_RE.fullmatch(host))


def parse_ssh_command(command: str) -> SshTarget:
    """Parse ``ssh [-i FILE] [-p PORT] user@host``, options before or after, and nothing else.

    FILE is a hint, not an address: anything but a key file of this site in ``~/.ssh`` is dropped, and the machine still opens.
    """
    if not command or len(command) > 512:
        raise UnsafeSshCommand("empty or oversized SSH command")
    if any(ch in command for ch in "\n\r\x00;|&`$<>"):
        raise UnsafeSshCommand("SSH command contains shell metacharacters")
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise UnsafeSshCommand(f"unparseable SSH command ({exc})") from None
    if not tokens or tokens[0] != "ssh":
        raise UnsafeSshCommand("SSH command does not start with ssh")

    port: Optional[int] = None
    key: Optional[str] = None
    destination: Optional[str] = None
    rest = tokens[1:]
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "-p" and i + 1 < len(rest):  # noqa: S105 (an ssh flag, not a password)
            if port is not None:
                raise UnsafeSshCommand("port given twice")
            value = rest[i + 1]
            if not value.isdigit() or not 1 <= int(value) <= 65535:
                raise UnsafeSshCommand("invalid SSH port")
            port = int(value)
            i += 2
            continue
        if token == "-i" and i + 1 < len(rest) and key is None and not rest[i + 1].startswith("-"):  # noqa: S105
            key = rest[i + 1]
            i += 2
            continue
        if token.startswith("-"):
            raise UnsafeSshCommand(f"unexpected ssh option {token!r}")
        if destination is not None:
            raise UnsafeSshCommand("unexpected extra argument in SSH command")
        destination = token
        i += 1

    if destination is None or destination.count("@") != 1:
        raise UnsafeSshCommand("SSH command has no user@host destination")
    user, host = destination.split("@")
    if not _USER_RE.fullmatch(user) or not _valid_host(host):
        raise UnsafeSshCommand("SSH destination has an unexpected user or host")
    return SshTarget(user=user, host=host, port=port or 22, key_file=key if key and _KEY_FILE_RE.fullmatch(key) else None)


def safe_ssh_command(command: Optional[str]) -> Optional[str]:
    """The normalised, validated form of a server SSH command, or None.

    Only this form is ever shown to the user: a tampered answer such as
    ``ssh -o ProxyCommand=... root@h`` must not end up on screen where it would
    be copied and pasted into a shell.
    """
    if not command:
        return None
    try:
        return parse_ssh_command(command).display()
    except UnsafeSshCommand:
        return None


def find_ssh_binary(env_path: Optional[str] = None, cwd: Optional[str] = None, name: str = "ssh") -> Optional[str]:
    """Locate ``ssh`` (or ``scp``, ``snpguest``: ``name``) on PATH, never in the current directory.

    ``shutil.which`` on Windows looks in the current directory first, so a
    ``ssh.exe`` or ``ssh.bat`` planted in a downloaded folder would run. Only
    absolute PATH entries other than the current directory are searched.
    """
    import os
    import sys

    here = os.path.normcase(os.path.realpath(cwd or os.getcwd()))
    raw = os.environ.get("PATH", "") if env_path is None else env_path
    if sys.platform.startswith("win"):
        exts = [e.lower() for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        names = [f"{name}{e}" for e in exts if e in (".exe", ".com")]  # never a .bat/.cmd script
    else:
        names = [name]
    for entry in raw.split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not os.path.isabs(entry):
            continue
        if os.path.normcase(os.path.realpath(entry)) == here:
            continue
        for exe in names:
            candidate = os.path.join(entry, exe)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


__all__ = ["SshTarget", "UnsafeSshCommand", "find_ssh_binary", "parse_ssh_command", "safe_ssh_command"]
