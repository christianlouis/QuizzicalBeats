# Trusted catalog sources

Quizzical Beats treats discovery, identity resolution, and import as separate steps.
A source is only refreshable when it has a provider-specific adapter and a fixture
test. A candidate must have a stable Spotify or Deezer track ID before approval.

## Production-ready adapters

| Source | Signal | Input | Stable identity | Adapter status |
| --- | --- | --- | --- | --- |
| [Spotify Top 10k snapshot](https://annas-archive.pk/blog/spotify/spotify-top-10k-songs-table.html) | broad popularity | HTML table | Spotify ID and ISRC | verified |
| [Official Singles Chart](https://www.officialcharts.com/charts/singles-chart/) | UK chart | server-rendered HTML | title and artist, then offline resolution | verified |
| [Deezer Top Tracks](https://api.deezer.com/chart/0/tracks?limit=100) | global chart | JSON API | Deezer track ID; ISRC from track lookup | verified |
| [NDR 2 playlist](https://www.ndr.de/ndr2/programm/ndr2-playlist,radioplaylist-ndr2-100.html) | German radio airplay | server-rendered HTML | title and artist, then offline resolution | verified |
| [ListenBrainz weekly recordings](https://api.listenbrainz.org/1/stats/sitewide/recordings?range=week&count=100) | open weekly listens | JSON API | MusicBrainz recording ID, then recording resolution | verified |
| [Last.fm top tracks](https://www.last.fm/api/show/chart.getTopTracks) and [tag top tracks](https://www.last.fm/api/show/tag.getTopTracks) | listener interest, curated genre/decade tags | JSON API with `LASTFM_API_KEY` | Last.fm track MBID when present, then MusicBrainz ISRC or exact Deezer resolution | verified once a key is configured; paused by default |

## Resolution services

| Service | Use | Constraint |
| --- | --- | --- |
| Internal Spotify archive | exact ISRC, Spotify ID, and conservative title/artist matching | metadata snapshot, read-only |
| [Deezer track API](https://api.deezer.com/track/3135556) | Deezer ID to ISRC and current preview metadata | bounded provider calls |
| [MusicBrainz recordings](https://musicbrainz.org/doc/MusicBrainz_API/Search) | recording identity and ISRC lookup | meaningful User-Agent and at most one call per second |

## Researched but not refreshable

| Source | Finding | Next requirement |
| --- | --- | --- |
| [RADIO BOB! playlist](https://www.radiobob.de/musik/playlist) | The web client references an IRIS search service and station 69 for the national stream, but the observed endpoint returns 404 externally and history requires login. | obtain a documented or permitted endpoint before adding an adapter |
| [setlist.fm API](https://api.setlist.fm/docs/1.0/index.html) | Structured artist/set/song data, useful for live staples and festival themes. It identifies artists with MusicBrainz IDs but not specific commercial recordings. | API key, per-artist query plan, and recording-resolution step |
| [Apple Music charts](https://developer.apple.com/documentation/applemusicapi/charts) | Structured storefront charts with Apple song IDs. | developer token plus Apple-ID-to-ISRC resolution |
| Billboard charts | Current pages return anti-automation/marketing HTML rather than chart rows. | licensed or documented chart feed |
| German official charts | Current public endpoint rejects the application fetch. | licensed or documented chart feed |
| Festival line-up pages | They contain artists, not tracks. | explicit artist-to-track selection policy, such as top recordings or recent setlists |

## Last.fm adapter

The Last.fm adapter (`musicround/helpers/lastfm_charts.py`) reads only the official
web service at `https://ws.audioscrobbler.com/2.0/`; it never scrapes last.fm pages.

- **Sources.** A source URL names the method, tag, and limit only, for example
  `https://ws.audioscrobbler.com/2.0/?method=tag.gettoptracks&tag=rock&limit=100`.
  `chart.gettoptracks` (global) and `tag.gettoptracks` are supported. Tags must be on
  the curated genre/decade allowlist (`LASTFM_ALLOWED_TAGS`), so free-form user tags
  such as "seen live" cannot become sources or song tags. A URL that contains an
  `api_key` is rejected; the key comes from `LASTFM_API_KEY` at request time and is
  never stored in candidates, runs, or logs.
- **Limits.** One API call per read, at most 200 tracks, at least one second between
  calls per process, an in-process cache of 30 minutes, and at most three attempts with
  exponential backoff (2 s, 4 s) for rate limits (error 29 / HTTP 429) and transient
  errors. Invalid keys, suspended keys, and bad parameters fail immediately. This stays
  well below Last.fm's published limit of five requests per second.
- **Run log.** Failed runs record `Last.fm missing_key`, `access_denied`,
  `rate_limited`, `unavailable`, `invalid_source`, or `schema_drift`.
- **Scores.** Listener counts are stored as the raw `source_score`; play count,
  Last.fm URL, artist MBID, chart kind, and tag go into the candidate evidence.
  `popularity` stays empty until Deezer (or the offline Spotify archive) supplies the
  catalog's own 0-100 score; a Last.fm number never overwrites it. `tag.getTopTracks`
  does not return listener counts, so tag candidates carry rank and tag only.
- **Resolution.** "Find exact track" first looks up the Last.fm recording MBID on
  MusicBrainz, then each ISRC on Deezer. Without a usable MBID it runs an exact Deezer
  title/artist search. Only remaster suffixes are ignored in titles (live, remix, and
  edit versions stay distinct), artist aliases come only from MusicBrainz, and a known
  duration must agree within 15 seconds. A row that does not resolve stays pending with
  `resolution_state: unresolved` and no provider ID, so it cannot be approved.
- **Import tags.** Imported songs get `source:lastfm` and `signal:chart`, plus
  `signal:listeners` for global charts or `lastfm-tag:<tag>` for tag charts. Ranks
  inside a tag chart do not produce `chart:top-N` tags.
- **Defaults.** `seed_default_seed_sources` registers the global chart and tag charts
  for 80s, 90s, rock, metal, and schlager, all paused with a weekly cadence. They can
  be enabled on the Catalog Sources page once `LASTFM_API_KEY` is set.

Album charts and festival line-ups remain research sources. They must never be
passed through the track parser because an album or artist cannot identify the
recording that should be imported.
