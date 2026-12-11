# Trusted catalog sources

Quizzical Beats treats discovery, identity resolution, and import as separate steps.
A source is only refreshable when it has a provider-specific adapter and a fixture
test. A candidate must have a stable Spotify or Deezer track ID before approval.

## Production-ready adapters

| Source | Signal | Input | Stable identity | Adapter status |
| --- | --- | --- | --- | --- |
| [Spotify Top 10k snapshot](https://annas-archive.pk/blog/spotify/spotify-top-10k-songs-table.html) | broad popularity | HTML table | Spotify ID and ISRC | verified |
| [Official Singles Chart](https://www.officialcharts.com/charts/singles-chart/) | UK chart | server-rendered HTML | title and artist, then exact Deezer resolution | verified |
| [Deezer Top Tracks](https://api.deezer.com/chart/0/tracks?limit=100) | global chart | JSON API | Deezer track ID; ISRC from track lookup | verified |
| [Apple Music most-played songs](https://rss.marketingtools.apple.com/) (DE, UK, US) | storefront charts, also covering German and US mainstream | public JSON feed, no credentials | Apple song ID; ISRC via Deezer/MusicBrainz resolution | verified |
| [NDR 2 playlist](https://www.ndr.de/ndr2/programm/ndr2-playlist,radioplaylist-ndr2-100.html) | German radio airplay | server-rendered HTML | title and artist, then exact Deezer resolution | verified |
| [ListenBrainz weekly recordings](https://api.listenbrainz.org/1/stats/sitewide/recordings?range=week&count=100) | open weekly listens | JSON API | MusicBrainz recording ID, then recording resolution | verified |
| [Last.fm top tracks](https://www.last.fm/api/show/chart.getTopTracks) and [tag top tracks](https://www.last.fm/api/show/tag.getTopTracks) | listener interest, curated genre/decade tags | JSON API with `LASTFM_API_KEY` | Last.fm track MBID when present, then MusicBrainz ISRC or exact Deezer resolution | verified once a key is configured; paused by default |
| [setlist.fm artist setlists](https://api.setlist.fm/docs/1.0/index.html) | live staples: songs an artist plays most in recent shows | JSON API with `SETLISTFM_API_KEY`, one source per artist MBID | artist MBID, then MusicBrainz aliases and exact Deezer resolution | verified once a key is configured; no default sources |

## Resolution services

| Service | Use | Constraint |
| --- | --- | --- |
| [Deezer track API](https://api.deezer.com/track/3135556) | Deezer ID to ISRC and current preview metadata | bounded provider calls |
| [MusicBrainz recordings](https://musicbrainz.org/doc/MusicBrainz_API/Search) | recording identity and ISRC lookup | meaningful User-Agent and at most one call per second |

## Researched but not refreshable

| Source | Finding | Next requirement |
| --- | --- | --- |
| [RADIO BOB! playlist](https://www.radiobob.de/musik/playlist) | The web client references an IRIS search service and station 69 for the national stream, but the observed endpoint returns 404 externally and history requires login. | obtain a documented or permitted endpoint before adding an adapter |
| Billboard charts | Current pages return anti-automation/marketing HTML rather than chart rows. No-go (#253); US coverage comes from the Apple Music US feed. | licensed or documented chart feed |
| German official charts | Current public endpoint rejects the application fetch; data is licensed only. No-go (#248); German coverage comes from the Apple Music DE feed. | licensed or documented chart feed |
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
  `popularity` stays empty until Deezer supplies the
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

## setlist.fm adapter

The setlist.fm adapter (`musicround/helpers/setlistfm.py`) reads only the official REST
API at `https://api.setlist.fm/rest/1.0/`; it never scrapes setlist.fm pages.

- **Sources.** One source per artist, provider `setlistfm`, source type `setlist`. The
  URL is the API endpoint for that artist's setlists plus a page budget, for example
  `https://api.setlist.fm/rest/1.0/artist/67f66c07-6e61-4026-ade5-7e782fad3a5d/setlists?pages=3`.
  The host must be `api.setlist.fm`, the path must name a valid MusicBrainz artist ID,
  and `pages` is capped at 5 (default 3, 20 setlists per page). A URL that carries an
  API key is rejected; the key comes from `SETLISTFM_API_KEY` and is sent only in the
  `x-api-key` header, never stored in candidates, runs, or logs.
- **Curated artists.** The editorial artist list in
  `musicround/helpers/setlistfm_artists.py` (Rolling Stone's "100 Greatest Artists" plus
  the first 100 of Wikipedia's best-selling artists, merged) seeds the sources. The
  hourly `catalog-sources refresh-due` job runs `sync_setlistfm_curated_artist_sources`
  once a week: each artist without a source is looked up on MusicBrainz (exact name or
  alias, score ≥ 90, narrowed by type and country; ties are skipped) and gets a weekly
  source with priority 70. It is create-only, so paused or edited sources stay as they
  are. To add or drop artists, edit the list; to stop one, pause its source.
- **Limits.** At most `pages` calls per read (fewer when the artist has fewer setlists),
  at least 0.6 seconds between calls per process, an in-process cache of six hours per
  page, and at most three attempts with exponential backoff (2 s, 4 s) for HTTP 429 and
  5xx. Invalid keys (401/403) and bad requests fail immediately. One weekly read of three
  pages per artist stays far below the free key's 2 requests/second and ~1,440/day.
- **Run log.** Failed runs record `setlist.fm missing_key`, `access_denied`,
  `rate_limited`, `unavailable`, `invalid_source` (including an unknown artist MBID), or
  `schema_drift`. Without a key the source shows "needs credentials" and is skipped by
  the scheduled refresh.
- **Aggregation.** Songs are merged across the setlists read by artist and a
  normalized title. A song counts once per setlist (a reprise in the encore does not
  double it). Tape songs (intro/outro music) and empty names are skipped. Each candidate
  keeps `setlist_count` (setlists it appeared in), `setlists_scanned`, `last_played`
  (ISO date), up to three `example_setlists` links (https setlist.fm only), the venue
  `countries`, the `artist_mbid`, and evidence tags `source:setlist-fm` and
  `live-staple`. Candidates are ranked by play count, then most recent play; the play
  count is the raw `source_score` and `popularity` stays empty until Deezer resolution.
- **Covers and medleys.** A cover keeps the original artist (`cover.name`/`cover.mbid`)
  as the candidate artist and is flagged `setlist_cover`, so it resolves to the original
  recording. Medleys and snippets (a name with " / " or info mentioning medley/snippet)
  are flagged `setlist_medley`; the resolver refuses them, so they never get a provider
  ID and can never be approved.
- **Resolution.** Every candidate starts with `recording_requires_resolution`.
  "Find exact track" uses the same resolver as Last.fm: MusicBrainz aliases for the
  artist MBID plus an exact Deezer title/artist match (only remaster suffixes are
  ignored, live/remix versions stay distinct). Unresolved rows stay pending with no
  provider ID. The trace is stored under `setlistfm_resolution`.
- **Import tags.** Imported songs get `source:setlist-fm`, `signal:setlist`, and
  `live-staple`. The rank inside one artist's setlists never produces `chart:top-N`.
- **Defaults.** No `setlistfm` sources are created automatically because no artist list
  has been chosen yet. The older `setlist-fm` research entry stays paused and points
  operators at the per-artist URL.

## Apple Music chart adapter

The Apple Music adapter reads Apple's public chart feed
(`https://rss.marketingtools.apple.com/api/v2/<storefront>/music/most-played/100/songs.json`).
Only URLs of that exact shape on Apple's feed hosts are refreshable. Each row keeps the Apple
song ID (the candidate's stable identity), release year, genres, storefront and chart band
(`chart:top-10`, `chart:top-40`, `chart:top-100`) as evidence. Anything that is not a
`feed.results` list of songs fails the run as schema drift; HTML responses are rejected.
The hourly `catalog-sources refresh-due` job creates the DE, UK and US sources if they are
missing, without touching existing rows, and reads them daily into the review queue.
