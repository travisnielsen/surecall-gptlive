import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

_APP_ENV_PREFIXES = (
    "ACS_",
    "ENTRA_",
    "EVENTGRID_",
    "FOUNDRY_",
    "GATEWAY_",
    "MCP_",
    "OPERATOR_",
    "TABLES_",
)
_APP_ENV_NAMES = {
    "APPLICATIONINSIGHTS_CONNECTION_STRING",
    "AUTH_MODE",
    "AZURE_CLIENT_ID",
    "LOG_LEVEL",
}


def load_local_environment(env_file: Path) -> None:
    if not env_file.is_file():
        raise FileNotFoundError(f"Create {env_file} before starting the server")
    for name in tuple(os.environ):
        if name in _APP_ENV_NAMES or name.startswith(_APP_ENV_PREFIXES):
            del os.environ[name]
    load_dotenv(env_file, override=True)


def main() -> None:
    env_file = Path("src/surecall_backend/.env")
    if not env_file.is_file():
        raise FileNotFoundError("Create src/surecall_backend/.env before starting the server")
    load_local_environment(env_file)

    uvicorn.run(
        "surecall_backend.api.app:app_from_environment",
        factory=True,
        host="127.0.0.1",
        port=8000,
        env_file=str(env_file),
        access_log=False,
        proxy_headers=False,
    )
