#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
. /etc/os-release
if [[ ${ID:-} != ubuntu ]]; then
    printf '%s\n' 'This setup script supports Ubuntu. With Docker Compose installed, use docker compose up -d --build on other systems.' >&2
    exit 1
fi

as_root=()
if (( EUID != 0 )); then
    as_root=(sudo)
fi

if ! "${as_root[@]}" docker compose version >/dev/null 2>&1; then
    "${as_root[@]}" apt-get update
    "${as_root[@]}" apt-get install -y ca-certificates curl
    "${as_root[@]}" install -m 0755 -d /etc/apt/keyrings
    "${as_root[@]}" curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    "${as_root[@]}" chmod a+r /etc/apt/keyrings/docker.asc
    "${as_root[@]}" tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    "${as_root[@]}" apt-get update
    "${as_root[@]}" apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

"${as_root[@]}" systemctl enable --now docker.service
"${as_root[@]}" docker compose up -d --build
