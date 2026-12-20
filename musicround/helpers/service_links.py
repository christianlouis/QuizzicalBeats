"""Turn pasted Spotify/Deezer links into the item IDs the importers need.

People copy links from the app's share menu, not raw IDs. These helpers accept
either form so the import pages can ask for "the link" in plain words.
"""

import re
from urllib.parse import urlparse

_SPOTIFY_ID = re.compile(r'^[A-Za-z0-9]{22}$')
_DEEZER_ID = re.compile(r'^\d{1,20}$')
_SPOTIFY_URI = re.compile(r'^spotify:(track|album|playlist):([A-Za-z0-9]{22})$')
# open.spotify.com/track/<id>, also with a locale prefix like /intl-de/
_SPOTIFY_PATH = re.compile(
    r'^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{22})/?$'
)
# www.deezer.com/track/<id>, also with a language prefix like /de/
_DEEZER_PATH = re.compile(r'^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(track|album|playlist)/(\d{1,20})/?$')

_SPOTIFY_HOSTS = {'open.spotify.com', 'play.spotify.com'}
_DEEZER_HOSTS = {'www.deezer.com', 'deezer.com'}


def parse_item_id(service, item_type, value):
    """Return the item ID from a pasted link or a bare ID, or ``None``.

    Args:
        service: ``'spotify'`` or ``'deezer'``.
        item_type: ``'track'``, ``'album'`` or ``'playlist'``.
        value: What the user pasted: a share link, a ``spotify:`` URI or an ID.

    Returns:
        The ID as a string, or ``None`` when the value is not a link to an item
        of that type on that service (a track link pasted into the album form
        is rejected instead of importing the wrong thing).
    """
    text = (value or '').strip()
    if not text or len(text) > 500:
        return None
    service = (service or '').lower()

    if service == 'spotify':
        if _SPOTIFY_ID.match(text):
            return text
        uri = _SPOTIFY_URI.match(text)
        if uri:
            return uri.group(2) if uri.group(1) == item_type else None
        match = _match_url(text, _SPOTIFY_HOSTS, _SPOTIFY_PATH)
    elif service == 'deezer':
        if _DEEZER_ID.match(text):
            return text
        match = _match_url(text, _DEEZER_HOSTS, _DEEZER_PATH)
    else:
        return None

    if match and match.group(1) == item_type:
        return match.group(2)
    return None


def _match_url(text, hosts, path_pattern):
    if '://' not in text:
        text = 'https://' + text
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in {'http', 'https'} or (parsed.hostname or '').lower() not in hosts:
        return None
    return path_pattern.match(parsed.path)
