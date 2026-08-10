"""python -m api.run_bot — запускает админ-бота управления API-ключами."""

import asyncio

from .telegram_bot import main

if __name__ == "__main__":
    asyncio.run(main())
