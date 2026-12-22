from importlib.metadata import version, PackageNotFoundError
import requests
from lrcdl.exceptions import TrackNotFound, RequestFailed

try:
    VERSION = version("lrcdl")
except PackageNotFoundError:
    # Running from a source checkout that isn't installed
    VERSION = "dev"

DEFAULT_HOST = "https://lrclib.net"
DEFAULT_HEADERS = {
    "User-Agent": f"lrcdl v{VERSION} (https://github.com/viown/lrcdl)"
}
REQUEST_TIMEOUT = 30  # seconds

def get_lyrics(track_name, artist_name, album_name, duration):
    params = {
        "track_name": track_name.strip(),
        "artist_name": artist_name.strip(),
        "album_name": album_name.strip(),
        "duration": duration
    }

    try:
        r = requests.get(f"{DEFAULT_HOST}/api/get", params=params, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)

        if r.status_code == 404:
            raise TrackNotFound()
        if not r.ok:
            raise RequestFailed(f"HTTP {r.status_code}: {r.text}")

        return r.json()
    except requests.RequestException as e:
        # Connection errors, timeouts and invalid JSON responses
        raise RequestFailed(str(e)) from e
