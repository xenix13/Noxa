# Building for Noxa

Noxa has a small public API for scripts, dashboards and other apps. Its addresses start with `/api/v1/` and they
are **stable**: within v1, a field or an address can be added, but never renamed, removed or given another meaning.
If something must change in a way that breaks it, it will come as `/api/v2/` and v1 will keep working alongside it
for at least one major version.

The other addresses under `/api/` are the ones the Noxa apps use. They change with Noxa, without notice: don't
build on them.

The exact contract (every address, parameter and field, with its type) is served by your server at
`/api/v1/openapi.json` (OpenAPI 3). Load it in any OpenAPI tool (Swagger UI, Postman, Insomnia) or generate a client
from it.

## Getting a key

1. In Noxa, **Settings → Connected devices → API keys → New key**. Give it a name (for example *Homepage*).
2. Copy the key (`nxk_…`): it is shown only once.
3. Send it with each request, in either header:

```
curl -H "Authorization: Bearer nxk_…" https://media.example.com/api/v1/me
curl -H "X-Api-Key: nxk_…" https://media.example.com/api/v1/stats
```

A key acts with the rights of the profile that created it: it only sees the libraries that profile may see, and the
administrator addresses only answer if the profile is an administrator. Delete a key in the same place to cut its
access at once.

An app can also get a key without asking anyone to copy it, by showing a code to type in Noxa: see
[connecting with a code](apps.md#connected-devices-and-api-keys) (`"kind": "api"`).

## Addresses

These addresses answer `GET` requests with JSON.

| Address | What it returns |
|---|---|
| `/api/v1/info` | Server name, Noxa version and API version. No key needed: use it to check that a server is a Noxa server. |
| `/api/v1/openapi.json` | The contract. No key needed. |
| `/api/v1/me` | The key's profile. |
| `/api/v1/libraries` | The libraries, with the number of titles in each. |
| `/api/v1/libraries/{id}/items` | Movies or shows of a library. `start` and `size` (1-200, 50 by default) page through them, `sort` is `title`, `added`, `year` or `rating`, `dir` is `asc` or `desc`. |
| `/api/v1/items/{id}` | A movie, show, season or episode, with its summary, genres and TMDB id. |
| `/api/v1/items/{id}/children` | The seasons of a show, or the episodes of a season. |
| `/api/v1/search?q=…` | Movies, shows and episodes whose title matches (2 characters or more). |
| `/api/v1/continue` | The profile's *Continue watching* row. |
| `/api/v1/recent` | Recently added titles (`limit`: 1-100, 20 by default). |
| `/api/v1/stats` | Counts for a dashboard: movies, shows, episodes, libraries, and playback in progress (administrators only, `null` otherwise). |
| `/api/v1/sessions` | Playback in progress: who, what, where in the title, direct play or conversion. Administrators only. |
| `/api/v1/watchlist` | The profile's watchlist. |

### Writing

These addresses change **the key's own profile** only (what it watched, where it stopped, its watchlist), never another
profile or the server's settings. They take and return JSON; the answer is the title as it is now (the same fields as
`/api/v1/items/{id}`, with `in_watchlist`).

| Request | What it does |
|---|---|
| `PUT /api/v1/items/{id}/watched` `{"watched": true}` | Marks a movie or an episode watched (`false`: not watched). On a show or a season, all its episodes. |
| `PUT /api/v1/items/{id}/position` `{"position_ms": 754000}` | Sets the resume point of a movie or an episode. Near the end, it counts as watched, as in the players. |
| `PUT /api/v1/watchlist/{id}` | Adds a movie or a show to the watchlist (for a season or an episode: its show). |
| `DELETE /api/v1/watchlist/{id}` | Removes it. |

```sh
curl -X PUT -H "Authorization: Bearer nxk_…" -H "Content-Type: application/json" \
     -d '{"watched": true}' https://media.example.com/api/v1/items/1234/watched
```

Every title (`Item`) has the same fields: `id`, `type` (`movie`, `show`, `season`, `episode`…), `title`, `year`,
`library_id`, `duration_ms`, `rating`, `content_rating`, `added_at` (Unix time), `poster` and `backdrop` (image
addresses on the server, to fetch with the same key), `watched` and `position_ms` (for the key's profile). Episodes
and seasons add `show_id`, `show_title`, `season` and `episode`; shows and seasons add `episode_count` and
`watched_count`. A field is always present; it is `null` when it is not known. `/api/v1/items/{id}` also gives
`summary`, `original_title`, `genres`, `released`, `tmdb_id`, `imdb_id`, `imdb_rating` and `in_watchlist`.

Errors use the usual HTTP codes with a JSON body `{"error": "…"}`: 401 without a valid key, 403 when the profile may
not do it, 404 when the title or library does not exist **or the profile may not see it**, 400 for a wrong parameter.

## Dashboard widget (Homepage)

[Homepage](https://gethomepage.dev) can show Noxa's counts with its `customapi` widget. In `services.yaml`:

```yaml
- Media:
    - Noxa:
        icon: https://media.example.com/icons/icon-192.png
        href: https://media.example.com
        widget:
          type: customapi
          url: http://noxa:8420/api/v1/stats
          headers:
            X-Api-Key: nxk_…
          mappings:
            - field: movies
              label: Movies
            - field: shows
              label: Shows
            - field: episodes
              label: Episodes
            - field: active_sessions
              label: Playing
```

Use the key of an administrator profile for the *Playing* count. [Homarr](https://homarr.dev) and other dashboards
that can read a JSON address work the same way with `/api/v1/stats`.

## Home Assistant

The [Noxa integration for Home Assistant](https://github.com/xenix13/noxa-homeassistant) (installable with HACS) is built
on this API: library counts, playback in progress and the latest additions as sensors, for dashboards and automations.

## Asking for more

Missing an address or a field? Open an issue on [GitHub](https://github.com/xenix13/Noxa/issues) and describe what you
want to build. What the Noxa apps do is not automatically in v1: an address joins it once its shape is worth promising.
