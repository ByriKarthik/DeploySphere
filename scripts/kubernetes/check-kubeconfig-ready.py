#!/usr/bin/env python3
"""Verify the synced kubeconfig has the expected root-only filesystem mode."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys


KUBECONFIG_PATH = Path("/run/deploysphere/kubernetes/kubeconfig")


def kubeconfig_is_ready(path: str | Path = KUBECONFIG_PATH, *, stat_func=os.stat) -> bool:
    """Check protected parent directories and file metadata without reading secrets."""
    kubeconfig = Path(path)
    try:
        metadata = [
            stat_func(kubeconfig.parent.parent, follow_symlinks=False),
            stat_func(kubeconfig.parent, follow_symlinks=False),
            stat_func(kubeconfig, follow_symlinks=False),
        ]
    except OSError:
        return False

    outer_directory, credential_directory, credential_file = metadata
    return (
        stat.S_ISDIR(outer_directory.st_mode)
        and outer_directory.st_uid == 0
        and stat.S_IMODE(outer_directory.st_mode) == 0o700
        and stat.S_ISDIR(credential_directory.st_mode)
        and credential_directory.st_uid == 0
        and stat.S_IMODE(credential_directory.st_mode) == 0o700
        and stat.S_ISREG(credential_file.st_mode)
        and credential_file.st_uid == 0
        and stat.S_IMODE(credential_file.st_mode) == 0o600
    )


def main() -> int:
    if not kubeconfig_is_ready():
        print("Restricted Kubernetes credential file is missing or has unsafe permissions.", file=sys.stderr)
        return 1
    print("Restricted Kubernetes credential file is ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
