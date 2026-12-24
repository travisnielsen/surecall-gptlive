from pathlib import Path

import uvicorn


def main() -> None:
    env_file = Path(".env")
    if not env_file.is_file():
        raise FileNotFoundError("Create .env in the repository root before starting the server")

    uvicorn.run(
        "surecall_backend.api.app:app_from_environment",
        factory=True,
        host="127.0.0.1",
        port=8000,
        env_file=str(env_file),
        access_log=False,
        proxy_headers=False,
    )
