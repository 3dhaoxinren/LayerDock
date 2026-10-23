"""Read GitHub stable release metadata. Never downloads or executes an update."""
from __future__ import annotations

import json
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler

from . import __version__

REPOSITORY = '3dhaoxinren/LayerDock'
REPOSITORY_URL = f'https://github.com/{REPOSITORY}'
RELEASES_URL = REPOSITORY_URL + '/releases/latest'
API_URL = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
MAX_RESPONSE = 512 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def stable_version(value):
    """Only bounded, stable semantic-version tags participate in ordering."""
    if not isinstance(value, str):
        raise ValueError('invalid version')
    match = re.fullmatch(r'v?(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})', value)
    if not match:
        raise ValueError('invalid version')
    return tuple(map(int, match.groups()))


def parse_release(payload, current=__version__):
    if not isinstance(payload, dict) or payload.get('draft') is not False or payload.get('prerelease') is not False:
        raise ValueError('not a stable release')
    tag = payload.get('tag_name')
    version = stable_version(tag)
    # Reconstruct the URL from a validated tag and the fixed repository, then
    # require GitHub's metadata to agree. No arbitrary browser URLs cross here.
    url = REPOSITORY_URL + '/releases/tag/' + tag
    if payload.get('html_url') != url:
        raise ValueError('unexpected release URL')
    return dict(status='available' if version > stable_version(current) else 'current',
                latest='.'.join(map(str, version)), release_url=url, error='')


def fetch_latest():
    request = Request(API_URL, headers={
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': f'LayerDock/{__version__}',
    })
    # nosec: path traversal — this opens a fixed HTTPS API URL, not a file path.
    with build_opener(_NoRedirect()).open(request, timeout=8) as response:
        content = response.read(MAX_RESPONSE + 1)
    if len(content) > MAX_RESPONSE:
        raise ValueError('release metadata too large')
    return json.loads(content)


class UpdateChecker:
    def __init__(self, on_change, fetch=fetch_latest):
        self._on_change, self._fetch = on_change, fetch
        self._lock = threading.Lock()
        self._last_attempt = None
        self.state = dict(status='idle', current=__version__, latest='',
                          release_url=RELEASES_URL, error='', checked_at='')

    def check(self):
        """One worker, at most once per minute, independent of printer locks."""
        with self._lock:
            now = time.monotonic()
            if self.state['status'] == 'checking' or (self._last_attempt is not None and now - self._last_attempt < 60):
                return dict(self.state)
            self._last_attempt = now
            self.state = dict(self.state, status='checking', error='')
            state = dict(self.state)
            self._on_change(state)
            threading.Thread(target=self._run, daemon=True, name='github-update').start()
            return state

    def _run(self):
        try:
            result = parse_release(self._fetch())
        except HTTPError as exc:
            code = 'rate_limit' if exc.code in (403, 429) else 'no_release' if exc.code == 404 else 'network'
            result = dict(status='error', error=code)
        except (OSError, URLError, TimeoutError):
            result = dict(status='error', error='network')
        except (ValueError, TypeError, KeyError):
            result = dict(status='error', error='invalid')
        except Exception:
            result = dict(status='error', error='network')
        with self._lock:
            self.state = dict(self.state, **result, checked_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            state = dict(self.state)
        self._on_change(state)
