#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

build_backend=false
build_gateway=false
for option in "$@"; do
  case "$option" in
    --build) build_backend=true; build_gateway=true ;;
    --build-backend) build_backend=true ;;
    --build-gateway) build_gateway=true ;;
    --gateway) ;; # Backward compatibility; the gateway is always deployed.
    *)
      echo "Usage: bash scripts/deploy.sh [--build | --build-backend] [--build-gateway]" >&2
      exit 2
      ;;
  esac
done

for command in terraform az; do
  if ! command -v "$command" >/dev/null 2>&1; then
    echo "Missing required command: $command" >&2
    exit 1
  fi
done

umask 077
bootstrap_plan="$(mktemp "${TMPDIR:-/tmp}/surecall-bootstrap.XXXXXXXX")"
full_plan="$(mktemp "${TMPDIR:-/tmp}/surecall-full.XXXXXXXX")"
trap 'rm -f -- "$bootstrap_plan" "$full_plan"' EXIT

confirm() {
  local answer
  read -r -p "$1 Type APPLY to continue: " answer
  if [[ "$answer" != "APPLY" ]]; then
    echo "Deployment stopped; plan was not applied." >&2
    exit 1
  fi
}

deployed_digest() {
  local service="$1" resource="$2" repository="$3" image digest
  if ! image="$(printf '%s\n' "try(${resource}.template[0].container[0].image, \"\")" |
    terraform -chdir=infra console -no-color)"; then
    echo "Could not read the deployed $service image from Terraform state." >&2
    return 1
  fi
  image="${image#\"}"
  image="${image%\"}"
  digest="${image##*@}"
  if [[ "$image" != */"$repository"@sha256:* || ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "No valid deployed $service image found in Terraform state; use --build for the first deployment." >&2
    return 1
  fi
  printf '%s\n' "$digest"
}

terraform -chdir=infra init -input=false
terraform -chdir=infra validate
terraform -chdir=infra plan -input=false \
  -target=azurerm_container_registry.backend -out="$bootstrap_plan"
confirm "Review the registry bootstrap plan."
terraform -chdir=infra apply -input=false "$bootstrap_plan"

registry="$(terraform -chdir=infra output -raw backend_registry_name)"
subscription="$(terraform -chdir=infra output -raw backend_registry_subscription_id)"
if "$build_gateway" && ! "$build_backend"; then
  digest="$(deployed_digest backend azurerm_container_app.backend surecall-gptlive)"
elif "$build_backend" && ! "$build_gateway"; then
  gateway_digest="$(deployed_digest gateway 'azurerm_container_app.gateway[0]' surecall-gateway)"
fi

if "$build_backend"; then
  tag="$(date -u +%Y%m%d%H%M%S)-$$"
  az acr build --subscription "$subscription" --registry "$registry" \
    --image "surecall-gptlive:$tag" .
  digest="$(az acr repository show --subscription "$subscription" --name "$registry" \
    --image "surecall-gptlive:$tag" --query digest --output tsv)"
elif ! "$build_gateway"; then
  if ! digest="$(az acr repository show-tags --subscription "$subscription" --name "$registry" \
    --repository surecall-gptlive --detail --orderby time_desc --top 1 \
    --query '[0].digest' --output tsv)"; then
    echo "Could not look up the registry image. For the first deployment, run with --build." >&2
    exit 1
  fi
  if [[ -z "$digest" || "$digest" == "None" ]]; then
    echo "No tagged backend image found. Run with --build to create one." >&2
    exit 1
  fi
fi
if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "The registry did not return a valid image digest; deployment stopped." >&2
  exit 1
fi
echo "Using backend image digest: $digest"

if "$build_gateway"; then
  gateway_tag="$(date -u +%Y%m%d%H%M%S)-$$"
  az acr build --subscription "$subscription" --registry "$registry" \
    --file Dockerfile.gateway --image "surecall-gateway:$gateway_tag" .
  gateway_digest="$(az acr repository show --subscription "$subscription" --name "$registry" \
    --image "surecall-gateway:$gateway_tag" --query digest --output tsv)"
elif ! "$build_backend"; then
  if ! gateway_digest="$(az acr repository show-tags --subscription "$subscription" --name "$registry" \
    --repository surecall-gateway --detail --orderby time_desc --top 1 \
    --query '[0].digest' --output tsv)"; then
    echo "Could not look up the gateway image. For the first deployment, use --build." >&2
    exit 1
  fi
fi
if [[ ! "$gateway_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "No valid gateway image digest found. Use --build to build it." >&2
  exit 1
fi
echo "Using gateway image digest: $gateway_digest"

terraform -chdir=infra plan -input=false -var="backend_image_digest=$digest" \
  -var="enable_gateway=true" -var="enable_gateway_webhook_identity=true" \
  -var="gateway_image_digest=$gateway_digest" -out="$full_plan"
confirm "Review the complete infrastructure plan."
terraform -chdir=infra apply -input=false "$full_plan"
terraform -chdir=infra output
