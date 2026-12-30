# Development

Set up this repository and run the backend and gateway on your machine. Run
commands from the repository root.

**The agents don't run locally.** `voice-assistant`, `call-observer` and their
models run in Microsoft Foundry, and calls arrive through Azure Communication
Services. [Deploy the solution to Azure](deployment.md) before you make a local
call. Setup and tests (steps 1, 2 and 5) work without a deployment.

| Runs on your machine | Runs in Azure |
| --- | --- |
| Gateway, backend, operator page, Azurite | Foundry agents and models, ACS, Teams Phone, Event Grid |

To change an agent, edit its files in [`voice/`](../voice/) and
[deploy](deployment.md#3-deploy), then update the agent versions in your gateway
`.env`. See [agent configuration](architecture.md#agent-configuration).

**Demo only:** Use synthetic data and a dedicated test number.

## 1. Install the tools

| Tool | Needed for |
| --- | --- |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Python 3.15 and Python packages (required) |
| Git, [Node.js 26+](https://nodejs.org/en/download) (current LTS) | Source and operator page (required) |
| [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), [Terraform 1.11+](https://developer.hashicorp.com/terraform/install) | Deployment |
| [PowerShell 7+](https://learn.microsoft.com/powershell/scripting/install) | Teams Phone setup |
| [Dev tunnels CLI](https://learn.microsoft.com/azure/developer/dev-tunnels/get-started) | Local phone calls |
| Docker, or WSL 2.9.3+ with `wslc.exe` | Local Table storage (Azurite) |

The setup script checks these but doesn't install them. You don't need to
install Python yourself.

### Install the dev tunnels CLI

| System | Command |
| --- | --- |
| Linux, WSL, macOS | `curl -sL https://aka.ms/DevTunnelCliInstall \| bash` |
| Windows | `winget install Microsoft.devtunnel` |

Open a new terminal, then sign in once with a Microsoft Entra, Microsoft or
GitHub account:

```sh
devtunnel user login
```

On WSL or a remote machine without a browser, add `-d` to sign in with a device
code.

## 2. Run the setup script

```sh
uv run --no-project scripts/setup_dev.py --validate
```

The [script](../scripts/setup_dev.py):

- installs the Python packages, including development tools, into `.venv`
- installs the web packages and builds the operator page
- creates the backend and gateway `.env` files, keeping any that exist
- installs the Teams and Graph PowerShell modules for your user
- installs the Azure CLI `application-insights` extension
- with `--validate`, runs the linter, type checker and tests

| Option | Effect |
| --- | --- |
| `--check-only` | Only reports missing tools |
| `--validate` | Runs the checks after setup |
| `--skip-deployment` | Skips the PowerShell modules and CLI extension |

## 3. Configure

Local calls use the deployed Azure resources, so finish the
[deployment](deployment.md) first. Then sign in:

```sh
az login --tenant <azure-tenant-id>
az account set --subscription <subscription-id>
```

Your account needs **Foundry User** on the Foundry project and **Communication
and Email Service Owner** on the ACS resource.

**Backend** (`src/backend/.env`): set `AUTH_MODE=disabled`. The other defaults
work with Azurite.

**Gateway** (`src/gateway/.env`): replace the placeholders. Most values are
already on the deployed gateway:

```sh
az containerapp show -g <resource-group> -n <gateway-app-name> \
  --query "properties.template.containers[0].env" -o table
```

Copy the ACS, Event Grid and Foundry values, both agent versions and the
transfer number. Set `GATEWAY_PUBLIC_URL` to your [tunnel URL](#4-run-locally), and keep
the local `MCP_*`, `GATEWAY_PORT` and `GATEWAY_AZURE_AUTH_MODE` settings.

## 4. Run locally

### Create a persistent tunnel (once)

A persistent tunnel keeps the same URL across sessions. Pick a unique name:

```sh
devtunnel create <tunnel-name> --allow-anonymous
devtunnel port create <tunnel-name> -p 8000 --protocol http
```

`--allow-anonymous` lets Event Grid and ACS reach the gateway, so anyone with
the URL can too. Host the tunnel only while testing.

### Start a session

1. Start Azurite (on WSL, `bash scripts/azurite_wsl.sh up` also works):

   ```sh
   docker run --rm -d --name demo-azurite \
     -p 127.0.0.1:11002:10002 mcr.microsoft.com/azure-storage/azurite:3.38.0 \
     azurite-table --skipApiVersionCheck --tableHost 0.0.0.0
   ```

2. Host the tunnel and leave it running:

   ```sh
   devtunnel host <tunnel-name>
   ```

   Copy the URL that looks like `https://<id>-8000.<region>.devtunnels.ms`, with
   no trailing slash. Don't use the `:8000` form or the `-inspect` URL. The first
   time, set it as `GATEWAY_PUBLIC_URL` in `src/gateway/.env`.

3. In another terminal, start the backend and gateway:

   ```sh
   uv run --locked bash scripts/run-local.sh
   ```

Don't expose the backend port (8002); it has no authentication in this mode.

If `devtunnel` reports an expired login, run `devtunnel user login` again. An
unused tunnel is deleted after 30 days; create it again and update the URL.

### Ship gateway debug logs (optional)

Local logs stay in your terminal unless you send them to Application Insights,
where they sit alongside the call traces. Add these to `src/gateway/.env` and
restart:

```sh
GATEWAY_LOG_LEVEL=DEBUG
GATEWAY_EXPORT_LOGS=true
APPLICATIONINSIGHTS_CONNECTION_STRING=<connection-string>
```

Get the connection string from the machine you deployed from:

```sh
az monitor app-insights component show --query connectionString -o tsv \
  --ids "$(terraform -chdir=infra output -raw backend_application_insights_id)"
```

Exported logs leave out exception messages and stack traces; those stay in the
terminal. Logs can contain call identifiers, so restore `INFO` when you finish.

### Send calls to your machine

Event Grid has one webhook for incoming calls, so switching it takes calls away
from the Azure gateway. Switch with no active calls, after the local gateway and
tunnel are running, because Event Grid validates the new URL. Run these steps
where you [deployed](deployment.md) from, since they need its Terraform state.

1. In `infra/terraform.tfvars`, keep
   `enable_gateway_event_subscription = true` and add:

   ```hcl
   gateway_webhook_origin = "https://<id>-8000.<region>.devtunnels.ms"
   ```

2. Apply it:

   ```sh
   bash scripts/deploy.sh
   ```

   Before typing `APPLY` on the second plan, check that the only resource change
   is the `url` of the Event Grid subscription.

3. Confirm the endpoint, then call the number. The resource group and topic name
   are both in `terraform -chdir=infra output -raw acs_eventgrid_system_topic_id`:

   ```sh
   az eventgrid system-topic event-subscription show \
     --name gateway-incoming-call -g <resource-group> \
     --system-topic-name <system-topic-name> --include-full-endpoint-url \
     --query destination.endpointUrl -o tsv
   ```

**Switch back** when you finish: remove `gateway_webhook_origin` and run
`bash scripts/deploy.sh` again. Until then, calls fail whenever your gateway or
tunnel is stopped.

Don't change the URL with `az eventgrid ... update`. It has no options for the
webhook's Microsoft Entra settings, and Terraform would overwrite the change.

### Operator page only

Set `AUTH_MODE=entra`, run `uv run --locked backend`, and open
`http://localhost:8000/operator`.

## 5. Check your changes

```sh
uv run --locked ruff check .
uv run --locked basedpyright
uv run --locked python -m unittest discover -s tests
(cd src/web && node --test)
```

Rebuild the operator page after editing it: `npm run build --prefix src/web`.

### Test the deployed observer (optional, billable)

This sends synthetic inputs to an agent in Foundry using your Azure CLI login:

```sh
RUN_FOUNDRY_RUNTIME_PROBE=1 \
FOUNDRY_TEST_ENDPOINT="<project-endpoint>" \
FOUNDRY_TEST_AGENT_NAME="call-observer" \
FOUNDRY_TEST_AGENT_VERSION="<version>" \
uv run --locked python -m unittest tests.test_foundry_runtime_live_contract -v
```

Add `RUN_FOUNDRY_CONTEXT_PROBE=1` for the extra context cases. Rate limits can
cause failures, and a pass doesn't guarantee correct classification on calls.

For log settings, see [logging](deployment.md#logging).

## Python version

The project requires Python 3.15. [`.python-version`](../.python-version) makes
`uv` use it, and both container images use `python:3.15-slim`. To add a
dependency, use `uv add` and commit the updated `uv.lock`.
