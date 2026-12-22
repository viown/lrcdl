import random
import time
from importlib.metadata import version, PackageNotFoundError
import requests
from lrcdl.log import logger
from lrcdl.exceptions import TrackNotFound, RequestFailed, RateLimited

try:
    VERSION = version("lrcdl")
except PackageNotFoundError:
    # Running from a source checkout that isn't installed
    VERSION = "dev"

DEFAULT_HOST = "https://lrclib.net"
DEFAULT_HEADERS = {
    "User-Agent": f"lrcdl v{VERSION} (https://github.com/viown/lrcdl)",
    # Identifies lrcdl to LRCLIB for a higher rate limit. This is public, not a secret
    "Lrclib-App-Id": "WBOTZd8TwU_GqcMmPXuOSuq7ShBl-ZT6K_UKj4rE8CY"
}
REQUEST_TIMEOUT = 30  # seconds
REQUEST_INTERVAL = 0.35  # seconds between requests, to stay under 180 per minute
MAX_RETRIES = 4
MAX_WAIT = 60  # seconds, give up if the server asks for longer than this

# Earliest time.monotonic() at which the next request may be sent
next_request_at = 0

def get_retry_delay(response, attempt):
    try:
        delay = int(response.headers["Retry-After"])
    except (KeyError, ValueError):
        delay = 2 ** attempt

    # LRCLIB asks for jitter so that clients don't all retry at the same moment
    return max(delay, 1) * random.uniform(1, 1.3)

def send_request(params):
    """Send a request, pacing it and retrying when the server is rate limiting or overloaded"""
    global next_request_at

    for attempt in range(MAX_RETRIES + 1):
        delay = next_request_at - time.monotonic()
        if delay > MAX_WAIT:
            raise RateLimited(f"LRCLIB asked to wait {round(delay)} seconds before trying again")
        if delay > 0:
            time.sleep(delay)

        try:
            r = requests.get(f"{DEFAULT_HOST}/api/get", params=params, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        finally:
            next_request_at = time.monotonic() + REQUEST_INTERVAL

        if r.status_code not in (429, 503):
            return r

        delay = get_retry_delay(r, attempt)
        next_request_at = time.monotonic() + delay
        logger.warning(f"LRCLIB returned HTTP {r.status_code}, next request in {delay:.1f} seconds")

    if r.status_code == 429:
        raise RateLimited(f"Still rate limited by LRCLIB after {MAX_RETRIES} retries")
    return r

def get_lyrics(track_name, artist_name, album_name, duration):
    params = {
        "track_name": track_name.strip(),
        "artist_name": artist_name.strip(),
        "album_name": album_name.strip(),
        "duration": duration
    }

    try:
        r = send_request(params)

        if r.status_code == 404:
            raise TrackNotFound()
        if not r.ok:
            raise RequestFailed(f"HTTP {r.status_code}: {r.text}")

        return r.json()
    except requests.RequestException as e:
        # Connection errors, timeouts and invalid JSON responses
        raise RequestFailed(str(e)) from e
