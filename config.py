from __future__ import annotations

import os
from dataclasses import dataclass
from dataclasses import replace
from pathlib import Path

import yaml
from dotenv import load_dotenv


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str) -> tuple[str, ...]:
    """A comma-separated setting, blanks dropped."""
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _pairs(value: str) -> tuple[tuple[str, str], ...]:
    """A comma-separated list of key=value settings, blanks dropped."""
    pairs = []
    for item in _list(value):
        key, sep, val = item.partition("=")
        if not sep or not key.strip() or not val.strip():
            raise ValueError(f"expected key=value, got {item!r}")
        pairs.append((key.strip(), val.strip()))
    return tuple(pairs)


def load_friendly(path: str | None) -> tuple[frozenset[str], frozenset[str]]:
    """The friendly networks never put on WiGLE (the house's, the neighbours'):
    (lower-case MACs, exact SSIDs) from a YAML file with `macs:` and `ssids:`
    lists. No path, no list; a path that can't be read stops the run rather
    than upload without it."""
    if not path:
        return frozenset(), frozenset()
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping with macs: and ssids:")
    macs = frozenset(mac.lower() for m in data.get("macs") or () if (mac := str(m).strip()))
    ssids = frozenset(ssid for s in data.get("ssids") or () if (ssid := str(s)))
    return macs, ssids


@dataclass(frozen=True)
class Settings:
    wigle_api_name: str
    wigle_api_token: str
    wigle_donate: bool
    pi_host: str
    pi_port: int
    pi_user: str
    pi_ssh_key_path: str
    pi_known_hosts_path: str | None
    pi_remote_dir: str
    pi_archive_dir: str
    pi_connect_timeout: float
    pi_probe_timeout: float
    min_file_age_seconds: int
    file_extensions: tuple[str, ...]
    compress: bool
    # Of file_extensions, the ones sent to WiGLE. The rest (Kismet's .kismet
    # databases) are archived on the Pi without upload: WiGLE recorded nothing
    # from 57 of them in a row, and the .wiglecsv of the same session already
    # carries every network.
    upload_extensions: tuple[str, ...] = (".wiglecsv",)
    # Every wardriving Pi a run syncs, in turn (#88): PI_HOSTS, or PI_HOST
    # alone. pi_host is the one being synced; for_host gives each Pi's copy.
    pi_hosts: tuple[str, ...] = ()
    # A Pi whose logs aren't in pi_remote_dir (bigragnar's Ragnar exports):
    # PI_REMOTE_DIRS, "host=/dir" pairs; its archive is <dir>/uploaded.
    pi_remote_dirs: tuple[tuple[str, str], ...] = ()
    # Never uploaded, from any Pi: FRIENDLY_NETWORKS_PATH (load_friendly).
    friendly_macs: frozenset[str] = frozenset()
    friendly_ssids: frozenset[str] = frozenset()

    @property
    def hosts(self) -> tuple[str, ...]:
        return self.pi_hosts or (self.pi_host,)

    def for_host(self, host: str) -> Settings:
        one = replace(self, pi_host=host, pi_hosts=(host,))
        if remote_dir := dict(self.pi_remote_dirs).get(host):
            one = replace(one, pi_remote_dir=remote_dir, pi_archive_dir=f"{remote_dir.rstrip('/')}/uploaded")
        return one

    @classmethod
    def from_env(cls) -> Settings:
        # Locally this picks up the repo's .env; in k8s the vars come from a Secret
        # and there's no .env, so this is a no-op.
        load_dotenv()

        remote_dir = os.environ.get("PI_REMOTE_DIR", "/var/log/kismet")
        hosts = _list(os.environ.get("PI_HOSTS", "")) or (os.environ["PI_HOST"],)
        friendly_macs, friendly_ssids = load_friendly(os.environ.get("FRIENDLY_NETWORKS_PATH"))
        return cls(
            wigle_api_name=os.environ["WIGLE_API_NAME"],
            wigle_api_token=os.environ["WIGLE_API_TOKEN"],
            wigle_donate=_bool(os.environ.get("WIGLE_DONATE", "false")),
            pi_host=hosts[0],
            pi_hosts=hosts,
            pi_port=int(os.environ.get("PI_PORT", "22")),
            pi_user=os.environ.get("PI_USER", "wigle-sync"),
            pi_ssh_key_path=os.path.expanduser(os.environ.get("PI_SSH_KEY_PATH", "~/.ssh/id_ed25519")),
            pi_known_hosts_path=os.path.expanduser(os.environ.get("PI_KNOWN_HOSTS_PATH", "")) or None,
            pi_remote_dir=remote_dir,
            pi_archive_dir=os.environ.get("PI_ARCHIVE_DIR", f"{remote_dir.rstrip('/')}/uploaded"),
            pi_connect_timeout=float(os.environ.get("PI_CONNECT_TIMEOUT", "10")),
            pi_probe_timeout=float(os.environ.get("PI_PROBE_TIMEOUT", "3")),
            min_file_age_seconds=int(os.environ.get("MIN_FILE_AGE_SECONDS", "300")),
            file_extensions=_list(os.environ.get("FILE_EXTENSIONS", ".kismet,.wiglecsv")),
            compress=_bool(os.environ.get("COMPRESS_UPLOADS", "true")),
            upload_extensions=_list(os.environ.get("UPLOAD_EXTENSIONS", ".wiglecsv")),
            pi_remote_dirs=_pairs(os.environ.get("PI_REMOTE_DIRS", "")),
            friendly_macs=friendly_macs,
            friendly_ssids=friendly_ssids,
        )
