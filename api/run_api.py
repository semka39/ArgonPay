"""python -m api.run_api — запускает HTTP API на ARGONPAY_API_HOST:ARGONPAY_API_PORT."""

import logging

import uvicorn

from . import config

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run("api.app:app", host=config.API_HOST, port=config.API_PORT, reload=False)
