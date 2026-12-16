# Music API v1 (stable contract)

Quizzical Beats stays a standalone application. External clients, first of all
[Quizarium](https://github.com/christianlouis/quizarium), talk to it through this
versioned API instead of copied catalog files or ad-hoc MCP calls. Both projects
can evolve independently as long as this contract holds.

- Base path: `/api/v1`
- Current contract version: **1.0** (returned as `api_version` in every body and in
  the `X-Music-API-Version` header)
- Machine-readable contract: OpenAPI 3.1, served unauthenticated at
  `GET /api/v1/openapi.json` (source: `musicround/contracts/music-api-v1.openapi.json`).
  The contract tests validate every response against its `components.schemas`.

## Versioning rules

1. Within major version 1, changes are **additive only**: new fields, new optional
   query parameters, new endpoints. Fields are never removed, renamed or retyped.
2. Clients must ignore fields they do not know.
3. A breaking change ships as `/api/v2`. `/api/v1` keeps running for at least one
   release after `/api/v2` is announced in the changelog.
4. The minor version (`1.0` → `1.1`) is bumped for every additive change.

## Licensing boundary

Audio output is hard to license for external use. The contract therefore separates:

| Surface | Contents | Who |
| --- | --- | --- |
| Metadata endpoints | artist, title, year, genre, ISRC, provider IDs, cover URL, tags, streaming **links** | any client holding the metadata token |
| Audio endpoint | generated snippet MP3 of a round | **own use only**: logged-in Quizzical Beats users, or the separate audio token |

Preview URLs are deliberately **not** part of the `Song` shape; `has_preview`
only says whether one exists. Print material (PDF) for kits is produced in
Quizarium; the PDF export here is **frozen**: it remains for own use, is not part
of the API and will not be extended.

## Authentication and scopes

```
Authorization: Bearer <token>
```

| Scope | Endpoints |
| --- | --- |
| `songs:read` | `GET /songs`, `GET /catalog`, `GET /rounds/{id}`, `GET /rounds/{id}/playlist` |
| `rounds:write` | `POST /rounds`, `POST /rounds/{id}/audio` |
| `audio:read` | `GET /rounds/{id}/audio` (own use only) |

Configure tokens with environment variables:

| Variable | Scopes |
| --- | --- |
| `MUSIC_API_TOKENS` | Explicit scoped tokens, comma-separated `name\|token\|scope+scope` entries, e.g. `quizarium\|<secret>\|songs:read` |
| `MUSIC_API_TOKEN` | `songs:read`, `rounds:write` |
| `MCP_BEARER_TOKEN` | `songs:read`, `rounds:write`, only while `MUSIC_API_TOKEN` is unset (lets one secret serve MCP and REST during migration) |
| `MUSIC_API_AUDIO_TOKEN` | `songs:read`, `audio:read` |
| `MUSIC_API_READ_TOKEN` | `songs:read` only (single field, no `name\|token\|scope` syntax; production uses it for Quizarium's catalog sync) |

Recommended for Quizarium: a dedicated `MUSIC_API_TOKENS` entry with only
`songs:read` (add `rounds:write` only if it builds rounds here). Never hand
`audio:read` to an external party.

Behaviour:

- Missing/unknown token → `401` with `WWW-Authenticate: Bearer`.
- Known token without the needed scope → `403 insufficient_scope`.
- No token with the needed scope configured on the server → `503 not_configured`
  (fails closed).
- Repeated authentication failures from one client → `429 rate_limited`
  (`AUTOMATION_RATE_LIMIT_ATTEMPTS` / `AUTOMATION_RATE_LIMIT_WINDOW_SECONDS`).
  Behind a proxy set `MUSIC_API_TRUST_X_FORWARDED_FOR=True`.
- Every authenticated principal (token name or session user) is limited to
  `MUSIC_API_RATE_LIMIT_PER_MINUTE` requests (default 120) → `429` with
  `Retry-After: 60`. These limits are per process; keep edge/WAF limits as well.
- The API is CSRF-exempt because it only accepts bearer tokens (the audio
  endpoint's session mode is read-only).

## Errors

Every 4xx/5xx body has the same shape:

```json
{"api_version": "1.0", "error": {"code": "invalid_request", "message": "limit must be between 1 and 100."}}
```

Codes: `invalid_request` (400), `unauthorized` (401), `not_found` (404),
`insufficient_scope` (403), `unprocessable` (422, e.g. no songs match the round
criteria), `rate_limited` (429),
`not_configured` (503).

## Shapes

### Song

```json
{
  "id": 17,
  "artist": "a-ha",
  "title": "Take on Me",
  "album": "Hunting High and Low",
  "year": 1985,
  "genre": "Pop",
  "isrc": "NOA008400010",
  "spotify_id": "2WfaOiMkCvy7F5fcp2zZ8L",
  "deezer_id": "664107",
  "cover_url": "https://…",
  "has_preview": true,
  "tags": ["80s"],
  "links": {
    "spotify": "https://open.spotify.com/track/2WfaOiMkCvy7F5fcp2zZ8L",
    "deezer": "https://www.deezer.com/track/664107"
  }
}
```

Provider IDs are always strings. `links` only contains providers the song is
known on.

### MusicRound

```json
{
  "id": 42,
  "name": "Pub Night",
  "round_type": "Manual",
  "criteria": "Explicit song selection",
  "review_status": "sent",
  "created_at": "2026-11-26T19:00:00Z",
  "updated_at": null,
  "audio_available": true,
  "tracks": [{"position": 1, "...": "all Song fields"}],
  "playlists": [{"provider": "spotify", "playlist_id": "37i9…", "url": "https://open.spotify.com/playlist/37i9…"}]
}
```

`playlists` lists streaming playlists already exported for the round
(status `ready`). Owner and sharing details are not exposed.

## Endpoints

### `GET /api/v1`

Unauthenticated discovery document: `api_version`, docs link and endpoint list.

### `GET /api/v1/songs` — search songs

| Parameter | Notes |
| --- | --- |
| `q` | free text over title, artist, album, genre, tags |
| `artist`, `title` | narrower filters |
| `year_min`, `year_max` | integers |
| `tag` | repeatable |
| `limit` | 1–100, default 20 |
| `offset` | default 0 |

Response `SongSearchResult`:

```json
{"api_version": "1.0", "query": "take", "total": 1, "limit": 8, "offset": 0, "songs": [Song]}
```

Ranking is identical to the MCP `find_songs` tool (same service function).

### `GET /api/v1/catalog` — catalog export

Replaces the copied snapshot file. Pages are ordered by song id and addressed by
an opaque cursor, so an export is resumable while the catalog grows.

| Parameter | Notes |
| --- | --- |
| `scope` | `all` (default) or `sent_rounds` (songs used in rounds marked *sent*, the semantics of Quizarium's old snapshot) |
| `limit` | 1–1000, default 500 |
| `cursor` | pass `next_cursor` from the previous page unchanged |

Response `CatalogPage`:

```json
{
  "api_version": "1.0",
  "scope": "sent_rounds",
  "total": 812,
  "limit": 500,
  "cursor": null,
  "next_cursor": "1534",
  "exported_at": "2026-11-29T10:00:00Z",
  "rows": [Song]
}
```

Loop until `next_cursor` is `null`.

Caching: every page carries a strong `ETag` (computed over the page content,
excluding `exported_at`) and `Cache-Control: private, max-age=300`. Send
`If-None-Match: <etag>` to get `304 Not Modified` when the page is unchanged.

### `POST /api/v1/rounds` — build a music round

```json
{"name": "Kit Round", "round_type": "random", "count": 8, "criteria": null, "song_ids": null}
```

`round_type`: `random`, `genre`, `decade`, `tag` (use `criteria` for the genre,
decade or tag) or `manual`. Passing `song_ids` forces a manual round in that
order. `count` is 1–50. The round is persisted as a private, ownerless draft and
counts towards song usage, exactly like the MCP `compile_round` tool.

Response `201` with `Location: /api/v1/rounds/{id}` and `{"api_version", "round": MusicRound}`.

### `GET /api/v1/rounds/{id}`

`{"api_version": "1.0", "round": MusicRound}`.

### `GET /api/v1/rounds/{id}/playlist` — playlist link

```json
{
  "api_version": "1.0",
  "round_id": 42,
  "playlists": [{"provider": "spotify", "playlist_id": "…", "url": "https://open.spotify.com/playlist/…"}],
  "tracks": [{"position": 1, "artist": "AC/DC", "title": "Back In Black", "links": {"deezer": "https://www.deezer.com/track/92720102"}}]
}
```

If no playlist was exported yet, `playlists` is empty; the per-track links still
let a client build its own playlist.

### `GET /api/v1/rounds/{id}/audio` — snippet MP3 (own use only)

Returns `audio/mpeg` with `Cache-Control: private, no-store`. Requires either a
logged-in Quizzical Beats user who can see the round, or a token with the
`audio:read` scope. Metadata tokens never unlock audio. `404 not_found` until the MP3 has been
generated (`audio_available` in `MusicRound`), `409 generating` while an API-started render runs,
`502 generation_failed` (with the reason in the message) when the last API-started render failed.

### `POST /api/v1/rounds/{id}/audio` — generate the snippet MP3

Rounds built through the API get no MP3 by themselves. This call starts the render in the
background and answers `202 {"status": "generating"}` at once (or `200 {"status": "ready"}` when the
MP3 already exists; body `{"force": true}` renders again). Poll `GET /rounds/{id}/audio` until it
returns the file. A second POST while a render runs does not start another one. Needs
`rounds:write`. The intro/outro voice is that of the account in `MUSIC_API_MP3_USER_ID`, otherwise
of the first admin. Render state lives in the web process: with several workers a GET may answer
`404` instead of `409`, so clients treat 404, 409 and 425 alike as "not ready yet".

## MCP parity

The REST endpoints and the MCP tools share `musicround/services/music_api.py`
and `musicround/services/automation.py`:

| REST | MCP tool | Service |
| --- | --- | --- |
| `GET /songs` | `find_songs` (legacy, richer shape kept stable) | `automation.find_songs` |
| `GET /catalog` | `music_catalog_page` | `music_api.catalog_page` |
| `POST /rounds` | `compile_round` | `automation.create_round` |
| `GET /rounds/{id}` | `music_round` | `music_api.get_round` |

## Quizarium integration

Quizarium (`server/kits/music.js`) should:

1. **Search:** `GET {QUIZZICAL_BEATS_API_URL}/api/v1/songs?q=<query>&limit=8` with
   `Authorization: Bearer $QUIZZICAL_BEATS_TOKEN`, read `body.songs[].{artist,title}`.
   The MCP `find_songs` call keeps working during the migration.
2. **Offline catalog:** replace `server/kits/data/quizzical-beats-catalog.json` with a
   periodic sync of `GET /api/v1/catalog?scope=sent_rounds&limit=1000` (follow
   `next_cursor`, keep the last `ETag` per page). Store `rows[].{artist,title}` the
   same way the snapshot did; fall back to the last synced copy when Quizzical Beats
   is unreachable.
3. **Contract test:** keep a copy of `music-api-v1.openapi.json` and validate a
   recorded sample response (or a live call in an integration job) against
   `components.schemas.CatalogPage` and `SongSearchResult`.

## Contract tests

`tests/test_music_api_v1.py` validates every endpoint response against the schema,
checks that the OpenAPI paths match the registered routes, covers auth
(401/403/429/503, scoped tokens, audio separation, session access, per-principal
rate limit), pagination,
`sent_rounds` scope, ETag/304 and MCP parity. Run:

```bash
pytest tests/test_music_api_v1.py -v
```
