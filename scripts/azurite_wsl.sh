#!/usr/bin/env bash
set -euo pipefail

if [[ $# -gt 1 ]]; then
    echo "Usage: bash scripts/azurite_wsl.sh [up|down|status|logs]" >&2
    exit 2
fi

if ! command -v wslc.exe >/dev/null 2>&1; then
    echo "wslc.exe is required. Update WSL to 2.9.3+ and enable Windows executable interop." >&2
    exit 1
fi

container=surecall-azurite-wsl
volume=surecall_azurite-data

case "${1:-up}" in
    up)
        volumes="$(wslc.exe volume list --quiet)"
        volumes="${volumes//$'\r'/}"
        if [[ $'\n'"$volumes"$'\n' != *$'\n'"$volume"$'\n'* ]]; then
            wslc.exe volume create "$volume"
        fi
        exec wslc.exe run -d --name "$container" \
            --restart always \
            -p 127.0.0.1:11000:10000 \
            -p 127.0.0.1:11001:10001 \
            -p 127.0.0.1:11002:10002 \
            -v "$volume:/data" \
            mcr.microsoft.com/azure-storage/azurite:3.37.0 \
            azurite --skipApiVersionCheck --location /data \
            --blobHost 0.0.0.0 --queueHost 0.0.0.0 --tableHost 0.0.0.0
        ;;
    down)
        wslc.exe container stop "$container"
        exec wslc.exe container remove "$container"
        ;;
    status)
        exec wslc.exe container inspect "$container"
        ;;
    logs)
        exec wslc.exe container logs --tail 100 "$container"
        ;;
    *)
        echo "Usage: bash scripts/azurite_wsl.sh [up|down|status|logs]" >&2
        exit 2
        ;;
esac
