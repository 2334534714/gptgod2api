import os

import uvicorn

from .main import create_app


def main():
    uvicorn.run(
        create_app(),
        host=os.getenv("GPTGODPOOL_HOST", "127.0.0.1"),
        port=int(os.getenv("GPTGODPOOL_PORT", "8048")),
        log_level=os.getenv("GPTGODPOOL_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
