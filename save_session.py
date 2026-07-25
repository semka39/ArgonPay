"""
save_session.py

Открывает https://finance.ozon.ru/ в видимом окне браузера. Ты авторизуешься
вручную (логин/пароль, смс-код и т.д.), затем возвращаешься в консоль и
нажимаешь Enter — скрипт сохранит cookies и localStorage (Playwright
storage_state) в файл ozon_session.json.

Запуск:
    python save_session.py
"""

import asyncio
import os

from playwright.async_api import async_playwright

TARGET_URL = "https://finance.ozon.ru/"
SESSION_FILE = "ozon_session.json"

# Тот же user-agent/локаль, что и в остальных скриптах модуля, чтобы сессия
# не "переезжала" между разными отпечатками браузера
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


async def main() -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            user_agent=_USER_AGENT,
        )
        page = await context.new_page()

        print(f"Открываю {TARGET_URL} ...")
        await page.goto(TARGET_URL, wait_until="networkidle")

        print()
        print("=" * 70)
        print("Авторизуйся в открывшемся окне браузера.")
        print("Когда полностью залогинишься (увидишь свой личный кабинет),")
        print("вернись сюда и нажми Enter, чтобы сохранить сессию.")
        print("=" * 70)

        await asyncio.get_event_loop().run_in_executor(None, input, "\nНажми Enter после авторизации... ")

        await context.storage_state(path=SESSION_FILE)
        print(f"\nСессия сохранена в {os.path.abspath(SESSION_FILE)}")

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
