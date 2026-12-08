# muzhik

**muzhik finds an Apple Music track preview through Apple's public iTunes Search API, then searches YouTube for the full recording.** It uses the track title, artist credits, and duration to rank candidates and recommends the best match as a download source for the original recording.

## How muzhik chooses a recording

- **Title and version.** The matcher checks the track name and looks for labels such as *live*, *remix*, or *karaoke* that could indicate a different recording.
- **Artist and album.** Artist credits help rank results. If the first search falls short, muzhik tries additional queries that include the album name or alternate artist credits.
- **Duration and explicit content.** The running time must be within five seconds of the Apple Music track. Conflicting explicit-content labels rule out an automatic match.
- **Source.** The matcher checks playback availability, the uploader reported by YouTube oEmbed, the channel ID, and the type of recording. An Art Track on the artist's Topic channel or a video on a matching artist or VEVO channel can qualify on metadata alone. Channel names are a heuristic.
- **Audio.** When comparing audio, muzhik looks for two six-second excerpts from the Apple preview in the YouTube recording. It compares changes in the audio spectrum. Both correlation scores must reach 0.72, and the two estimates of the preview's starting position must agree within 0.35 seconds. Other parts of the recording may still differ.

The mini app checks audio first when a usable preview is available for a track up to 20 minutes long. It stops at the first confirmed match. If it cannot compare audio, it offers up to two candidates based on metadata. The CLI starts with metadata and uses audio to resolve uncertain matches.

## Quick start

Use Python 3.11–3.15. Activate a virtual environment and run these commands from the repository root.

```sh
python -m pip install .
muzhik search "STELLA LEFTY Boston" --country us
muzhik match 1884403093 --country us
muzhik match "https://music.apple.com/us/song/boston/1884403093" --metadata-only
```

Both commands return JSON. A match includes the YouTube URL, uploader, and verification method. For Apple Music links, the CLI reads the storefront from the URL. Numeric track IDs default to the US storefront. For Japan, muzhik checks English and Japanese metadata for the same Apple track ID. Availability depends on the storefront and the location of the YouTube request.

### CLI matching and exit codes

The CLI starts with YouTube Music songs, then tries a query without the separator and searches video results. If the first candidate fails verification, it tries an album-specific query. It checks up to four additional candidates per metadata variant. Audio comparison runs in memory. Use `--metadata-only` to skip it.

| Status | Result | Exit code |
|---|---|---:|
| `metadata` | Metadata matched. See `match.url` for the recording. | 0 |
| `audio` | Both excerpts matched. See `match.audio` for scores and offsets. | 0 |
| `review` | Choose manually. See `flags` for the reasons. | 2 |
| `not_found` | The search returned no candidates. | 2 |
| `error` | Invalid input or a failed request. | 1 |

## Mini app

After installation, run `muzhik-web` and open [127.0.0.1:5088](http://127.0.0.1:5088/). The app needs outbound HTTPS access to Apple Music, YouTube, and their media servers. Set `MUZHIK_PORT` to change the local port.

### Search, previews, and downloads

On the home and search screens, the app prepares tracks on the current page one at a time and saves the results on the server. **YouTube options** starts an interactive lookup while the background queue continues. If the track is already being processed, the dialog shows its current progress. **Download** in the track row retrieves the first available MP3.

For each lookup, the app requests the first pages of songs and videos in parallel. It filters candidates by title, duration, and explicit-content labels before downloading audio. When artist credits differ between catalogs, a YouTube Music track with the same title and lead artist can still qualify for audio verification.

As soon as a recording matches the Apple preview, the app offers a ten-second sample. The download button appears when the MP3 is ready. If encoding fails, the app tries the next candidate. If two metadata matches produce byte-for-byte identical MP3s, the app keeps only the first.

Both download buttons use the filename `Artist - Title.mp3`. The app embeds Apple Music artwork and tags for the title, artists, and available album, genre, date, track number, and disc number. Previously cached files receive these tags on their next download.

### Storage and background jobs

Set `MUZHIK_STORAGE=postgres` and `MUZHIK_DATABASE_URL` to store successful matches, candidate order, WAV previews, and MP3 files in PostgreSQL. The cache key combines the storefront and Apple track ID. Results persist without expiration, so other users can retrieve the same files after a restart or after the source video disappears.

Concurrent requests share a lookup. If a process crashes, another process can resume the job after its two-minute lease expires. Empty results and failed requests become eligible for retry after ten seconds.

Every day at 07:00 Moscow time, `muzhik-chart.timer` publishes the chart and queues missing recordings in one transaction. `muzhik-chart-worker.service` processes them in order and retries failed jobs after a delay. Each page includes ready links for visible tracks. The browser caches up to 200 matches per tab.

To migrate an older installation, run `python -m muzhik.web.migrate_media <sqlite> <chart.json>`. The migration checks saved previews and MP3s byte for byte.

For local SQLite storage, set `MUZHIK_CACHE_DB` to the database file path. The default is `muzhik/variants.sqlite3` under `LOCALAPPDATA`, `XDG_DATA_HOME`, or `~/.local/share`. Processes on the same server must share a local file path. Disk usage grows with the number of saved recordings.

To measure an uncached lookup, run `python reports/profile_lookup.py 1889992115 --region us`. The profiler reports when downloads started, how many completed, and when the first preview became available. [Timing breakdown](reports/lookup-latency.md)

### Telegram access and personal libraries

For a public deployment, set `PUBLIC_HOST`, `BOT_TOKEN`, and `MUZHIK_DATABASE_URL`. Launch the mini app over HTTPS from a Telegram Web App button. The server verifies the launch signature and timestamp before creating a secure session. Anonymous requests to pages, APIs, and files receive HTTP 403. Local search works over loopback. Personal libraries require a verified session.

Use a dedicated PostgreSQL database and a role with permission to create tables in its schema. Pass the connection string through `MUZHIK_DATABASE_URL` and run `flask --app muzhik.web.app library init-db`. You can safely run this command more than once.

- **Navigation.** The header contains Search, Playlists, and a circular profile button. The profile shows the verified Telegram account.
- **Downloads.** This personal playlist always appears first. Authenticated MP3 and ZIP downloads add tracks to the history. Repeat downloads move an existing entry to the top. Previews and background preparation leave the history unchanged.
- **Playlists.** Use **+** in search results to add a song to an existing or new playlist. You can also open search from a playlist. Long-press a track to select multiple songs, then download a ZIP, add the selection to a playlist, or cancel.
- **ZIP files.** Each archive contains the first prepared MP3 for each selected track, with Apple Music tags. The download link is tied to the current session. If a track is unavailable, you can retry. Duplicate filenames receive numeric suffixes.
- **Ownership.** PostgreSQL stores playlists, membership, track order, and download history by Telegram user ID. Unique constraints prevent duplicate entries during repeated or concurrent additions. All users share the audio cache.

## Testing

```sh
python -m pip install ".[test]"
python -m pytest -q
```

Integration tests create isolated schemas in the database specified by `MUZHIK_TEST_DATABASE_URL`. For browser tests, install the `browser-test` extra, set `MUZHIK_UI_TEST=1`, and run `python -m pytest tests/test_library_ui.py tests/test_page_queue.py`. These tests cover two accounts, narrow screens, long presses, playlist creation, ZIP downloads, and the contents of Downloads.

### Pre-commit checks

After cloning, install the test dependencies and enable the repository hooks.

```sh
python -m pip install -e ".[test]"
git config --local core.hooksPath .githooks
```

Before every commit, the hook runs pytest on a separate copy of the staged files. A failing test blocks the commit. Run `python scripts/check_commit.py` to perform the same check manually. GitHub Actions also runs PostgreSQL and Chrome tests on pushes and pull requests.

## Evaluation

Two reports document the experiments behind the matcher. In the second set of 100 tracks, 73 matched using localized Apple metadata and seven more matched through audio comparison. The results reflect the catalogs on November 28, 2026. [100 US tracks](reports/us.md) · [100 UK and Japanese tracks](reports/uk-jp.md)

To repeat the search with saved track IDs and current catalog results, run:

```sh
python reports/rerun.py --chart jp --limit 5 --metadata-only
```

## License

muzhik is licensed under the [GNU Lesser General Public License, version 3 only](LICENSE) (`LGPL-3.0-only`). Its terms incorporate the [GNU General Public License, version 3](COPYING).

The bundled spotDL modules retain their [MIT license](src/muzhik/_spotdl/LICENSE). The [bundled fonts](src/muzhik/web/static/fonts) are distributed under the SIL Open Font License.

## Attribution

The package includes three adapted ranking modules from spotDL 4.6.0, commit `58ced9af69dce17d33ff280bafbcc917a9dba0aa`. The remaining components are installed as dependencies. [Upstream project](https://github.com/spotDL/spotify-downloader) · [spotDL module license](src/muzhik/_spotdl/LICENSE)
