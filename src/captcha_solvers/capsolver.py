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


class CapSolverAdapter(CaptchaSolver):
    def __init__(self):
        self.api_key = os.environ.get('CAPTCHA_API_KEY', '')
        self.base_url = _resolve_api_url('https://api.capsolver.com')

    async def solve_turnstile(self, sitekey: str, url: str) -> str | None:
        if not self.api_key:
            logging.warning("CAPTCHA_API_KEY not set for capsolver")
            return None

        logging.info("Solving Turnstile captcha via CapSolver...")
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # Create task
                payload = {
                    "clientKey": self.api_key,
                    "task": {
                        "type": "AntiTurnstileTaskProxyLess",
                        "websiteURL": url,
                        "websiteKey": sitekey,
                    }
                }
                async with session.post(f"{self.base_url}/createTask", json=payload) as resp:
                    result = await resp.json()

                if result.get("errorId", 1) != 0:
                    logging.error("CapSolver createTask error: %s",
                                  log_redact.redact_text(str(result.get("errorDescription", "Unknown"))))
                    return None

                task_id = result.get("taskId")
                if not task_id:
                    logging.error("CapSolver returned no taskId")
                    return None

                # Poll for result (up to ~90s)
                for _ in range(45):
                    await asyncio.sleep(2)
                    poll_payload = {
                        "clientKey": self.api_key,
                        "taskId": task_id
                    }
                    async with session.post(f"{self.base_url}/getTaskResult", json=poll_payload) as resp:
                        result = await resp.json()

                    status = result.get("status")
                    if status == "ready":
                        token = result.get("solution", {}).get("token")
                        if token:
                            logging.info("CapSolver returned Turnstile token")
                            return token
                        logging.error("CapSolver result missing token")
                        return None
                    elif status == "failed":
                        logging.error("CapSolver task failed: %s",
                                      log_redact.redact_text(str(result.get("errorDescription", "Unknown"))))
                        return None

                logging.error("CapSolver polling timed out")
                return None

        except Exception as e:
            logging.error("CapSolver error: %s", log_redact.redact_text(str(e)))
            return None
