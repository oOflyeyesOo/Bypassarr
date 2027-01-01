import asyncio
import logging
import os

import log_redact
from captcha_solvers.base import CaptchaSolver

_HTTP_TIMEOUT_SECONDS = 30


def _resolve_api_url(default_url: str) -> str:
    raw = (os.environ.get('CAPTCHA_API_URL') or '').strip().rstrip('/')
    if not raw:
        return default_url
    if raw.startswith(('https://', 'http://')):
        return raw
    logging.warning("Invalid CAPTCHA_API_URL=%r; using default %s", raw, default_url)
    return default_url


class TwoCaptchaAdapter(CaptchaSolver):
    def __init__(self):
        self.api_key = os.environ.get('CAPTCHA_API_KEY', '')
        self.base_url = _resolve_api_url('https://2captcha.com')

    async def solve_turnstile(self, sitekey: str, url: str) -> str | None:
        if not self.api_key:
            logging.warning("CAPTCHA_API_KEY not set for twocaptcha")
            return None

        logging.info("Solving Turnstile captcha via 2Captcha...")
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # Submit task
                params = {
                    "key": self.api_key,
                    "method": "turnstile",
                    "sitekey": sitekey,
                    "pageurl": url,
                    "json": 1,
                }
                async with session.post(f"{self.base_url}/in.php", params=params) as resp:
                    result = await resp.json()

                if result.get("status") != 1:
                    logging.error("2Captcha submit error: %s",
                                  log_redact.redact_text(str(result.get("request", "Unknown"))))
                    return None

                captcha_id = result.get("request")

                # Poll for result (up to ~90s)
                for _ in range(18):
                    await asyncio.sleep(5)
                    poll_params = {
                        "key": self.api_key,
                        "action": "get",
                        "id": captcha_id,
                        "json": 1,
                    }
                    async with session.get(f"{self.base_url}/res.php", params=poll_params) as resp:
                        result = await resp.json()

                    if result.get("status") == 1:
                        token = result.get("request")
                        logging.info("2Captcha returned Turnstile token")
                        return token
                    elif result.get("request") != "CAPCHA_NOT_READY":
                        logging.error("2Captcha error: %s",
                                      log_redact.redact_text(str(result.get("request", "Unknown"))))
                        return None

                logging.error("2Captcha polling timed out")
                return None

        except Exception as e:
            logging.error("2Captcha error: %s", log_redact.redact_text(str(e)))
            return None
