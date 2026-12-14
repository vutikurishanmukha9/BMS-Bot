# Movie Ticket Watch

Movie Ticket Watch is a Telegram bot that alerts you when movie bookings open or when seats matching your preferences become available. Choose a platform, movie, theatre, date, and showtime, then specify the seats you want. The bot monitors availability and sends you a link when the source provides one. You complete the booking with the provider.

[Quick start](#quick-start-on-windows) · [Create a watch](#create-a-watch) · [Commands](#telegram-commands) · [Troubleshooting](#troubleshooting) · [Availability feeds](#availability-feeds)

## Platform coverage

| Platform | Booking availability | Seat availability |
| --- | --- | --- |
| District | Uses the public movie listing for the selected booking region and date. | Reads the public seat map for a verified session with [optional browser setup](#optional-district-seat-maps). |
| BookMyShow | Uses BookMyShow showtimes published on the [seats.movie cinema page](https://seats.movie/). | Uses the seat map on seats.movie when it has a current map for that show. |

Coverage depends on what each source publishes for your location and date. A BookMyShow showtime can appear on BookMyShow before it appears on seats.movie. An [availability feed](#availability-feeds) can supply booking and seat data for either platform. [seats.movie coverage and refresh notes](https://seats.movie/support)

## Quick start on Windows

1. Install Python 3.10 or later and open PowerShell in the repository folder. If you need a local copy, run these commands first.

   ```powershell
   git clone https://github.com/vutikurishanmukha9/BMS-Bot.git
   Set-Location BMS-Bot
   ```

2. In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather) and save the bot username and token. [Telegram bot setup guide](https://core.telegram.org/bots/tutorial#obtain-your-bot-token)

3. Create `.env` from the example if you are setting up the bot for the first time.

   ```powershell
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   notepad .env
   ```

   Set `TELEGRAM_BOT_TOKEN` to the token from BotFather. Set `BOT_PASSPHRASE` to a private passphrase of at least 16 characters. The token connects the program to Telegram. The passphrase activates your owner chat. Keep both private.

4. If you want seat alerts from District's public seat maps, complete the [District browser setup](#optional-district-seat-maps). Then start the bot.

   ```powershell
   python bot.py --supervise
   ```

   Supervised mode restarts the bot after a monitoring or delivery worker failure. For a single run, use `python bot.py`. Run one instance per bot token and keep it running on an internet-connected machine. Press **Ctrl+C** to stop it.

5. Open a private Telegram chat with your bot and send `/start YOUR_PASSPHRASE`, substituting the value from `.env`. The first chat to enter the correct passphrase becomes the owner. Send `/watch` to create your first watch.

### Optional District seat maps

To check individual District seats through the public booking site, install Playwright using the same Python installation that runs the bot.

```powershell
python -m pip install playwright
```

| `DISTRICT_BROWSER` | What to use |
| --- | --- |
| `msedge` | An installed copy of Microsoft Edge. This is the Windows default. |
| `chrome` | An installed copy of Google Chrome. |
| `chromium` | Playwright's bundled Chromium. Run `python -m playwright install chromium`. |
| `off` | District public booking checks only. A configured District feed can still provide seat data. |

Set the browser in `.env` and restart the bot. The browser reads the seat map in a separate headless session. [Playwright browser setup](https://playwright.dev/python/docs/browsers)

## Create a watch

1. Send `/watch`. Choose **BookMyShow** or **District**, then enter your city, town, or village. Pick a movie from the published list or choose **Type movie name** if the title is missing. BookMyShow titles come from seats.movie and District titles come from District.
   If your locality has no published catalog, choose **Search another booking region** and enter the nearby city or town where the platform lists your cinema. Your watch keeps your original locality.
2. Pick a theatre from the list, or use **Type theatre name** to enter it yourself. Choose the date on the calendar. **Today**, **Tomorrow**, and all displayed showtimes use India Standard Time (IST).
3. Pick a published showtime, choose **Any showtime** to watch the full date, or use **Pick a time** to enter a missing time. When a configured feed supplies showtimes, those appear in the picker.
4. Enter a row such as `J`, or choose **Any row, any seat**. Enter how many seats you want, from 1 to 10.
5. Review the theatre, date, time, and booking region. Open **Preferences** to adjust alerts and seat filters, then tap **Save watch**. Use **Back** to change an answer, `/cancel` to discard the draft, or `/watch` to resume it later.

### Start from a link or find a missing listing

- **Exact show.** Send `/watch` followed by a BookMyShow or District seat-selection link, or paste the link at the first watch prompt. The bot fills in the details it can verify. Enter the location or date if prompted. The review card shows when the linked session is still awaiting verification.
- **Different booking region.** Tap **Search another region** if the source lists your theatre under a nearby city or a different spelling. Your watch keeps the locality you entered and shows which booking region is queried.
- **Listing link.** At the listing prompt, paste a BookMyShow cinema or seat-selection link, a seats.movie cinema or show link, or a District movie link for the chosen region.
- **Listing still missing.** Tap **Watch by name** to keep checking for a matching public listing. Use the movie and theatre names as published by the source. With a configured feed, use **Skip link** to monitor without a public listing link.

Create one watch per platform if you want to track both.

### Seat preferences

| Setting | How it works |
| --- | --- |
| **Seat row** | Choose a specific row or **Any row, any seat**. With any row, seats may be spread across multiple rows unless you require **Seats together**. |
| **Seats together** | Requires a contiguous group in one row. Aisles and gaps break a group. The source must publish enough position information to verify it. |
| **Seat category** | Choose a published category or type a name such as `Balcony`. For a specific row, matching row labels in separate categories are evaluated independently. |
| **Screen** | Use **Choose screen** at the showtime or row step, or select **All matching screens**. Use **Browse rows** to see published row labels for the chosen screen and category when available. You can type the screen or row label when those options are missing. |
| **Language and format** | Any language and format qualify by default. Use the names shown on the booking site to narrow the watch. |
| **Price ceiling** | Sets the maximum published price in INR per seat. It applies to preferred and nearby seats. Fees may be extra. |
| **Nearby rows** | For a specific preferred row, enter a range such as `H-K` or a list such as `H, I, K`. The bot can suggest up to three contiguous groups when the preferred row falls short. Send `Off` to disable suggestions. |
| **Alert types** | Choose **Booking opens**, **My seats are available**, or **Both**. **Both** is the default. Seat alerts include nearby suggestions if you enable them. |

To change a saved watch, open it from `/list` and tap **Edit** or **Change seats**.

## Telegram commands

| Command | What it does |
| --- | --- |
| `/help` | Show the bot's command guide. |
| `/watch` | Create a watch or resume an unfinished setup. |
| `/back`, `/cancel` | Go back one setup step or discard the current draft. |
| `/list` | Open your watch cards. Use **More watches** to see the next page. |
| `/status 1` | Show the latest booking and seat status for watch #1. |
| `/edit 1` | Edit the watch and keep its number. |
| `/pause 1`, `/resume 1` | Pause checks and clear pending alerts for the watch, or resume with a fresh check. |
| `/stop 1` | Remove the watch. |
| `/clear` | Ask for confirmation before deleting eligible recent messages in the private chat. |
| `/health` | Owner only. Show worker activity, the alert queue, and each source's latest check duration, scheduling delay, and last usable result. |

Replace `1` with the watch number shown by `/list`. Each chat can have up to 25 active watches, including paused watches that have yet to end.

For a larger recent chat cleanup, reply to the oldest message you want to include with `/clear`. Telegram generally limits bot deletions to messages younger than 48 hours. [Telegram deletion rules](https://core.telegram.org/bots/api#deletemessage)

## How checks and alerts work

- **Booking vs. seats.** A show can be bookable while its seat map, row, category, or price is still unverified. `/status` displays booking and seat availability separately. **Unconfirmed** means the source has yet to verify a matching show. **Unknown** means the bot could not verify the current result. After a failed booking check, previous showtimes can appear as **Last known showtimes**.
- **Seat transitions.** When the source identifies individual sessions, the bot can alert when each session first matches your seat preferences and again after a verified shortage. A failed check preserves the last confirmed state. In **Both** mode, a single alert can cover booking and seat availability when both become known together.
- **Timing.** A saved or resumed watch is scheduled for a check. While waiting to alert on booking opening, defaults are about 60 seconds on public listings and 15 seconds with a feed. Booking-only watches skip public seat maps. Seat checks can rotate across shows, and source refresh rates, outages, and rate limits affect delivery time.
- **Expiry and delivery.** A watch for a specific showtime ends when it starts. An **Any showtime** watch runs until the end of the selected date in IST. Queued alerts for a specific show expire at its start time. Seat alerts delayed beyond two minutes require a fresh seat check.
- **State.** The bot creates `data/watches.sqlite3` in the repository folder. Keep this file when moving or restarting the bot to preserve watches, drafts, registrations, and pending alerts.

## Invite beta users

1. Activate the owner chat first.
2. Set `BOT_BETA_INVITE_CODE` to a separate code of at least 16 characters in `.env`, then restart.
3. Share the bot username and beta code with your testers. They send `/start YOUR_BETA_INVITE_CODE` in their own private chat.

Each chat has its own watches, watch numbers, drafts, and alerts. Clear the beta code and restart to close new signups. Existing beta users retain access.

## Configuration

Copy [.env.example](.env.example) to `.env` for a new installation. Environment variables override values from the file. Restart the bot after changing settings.

| Setting | Purpose | Default |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token from BotFather. | Required |
| `BOT_PASSPHRASE` | Owner activation passphrase of at least 16 characters. | Required |
| `BOT_BETA_INVITE_CODE` | Optional beta signup code of at least 16 characters, separate from the owner passphrase. | Empty |
| `DISTRICT_BROWSER` | Browser for public District seat maps. | `msedge` on Windows |
| `BOOKING_POLL_SECONDS` | Interval while a watch is waiting for an opening alert. | `15` |
| `POLL_SECONDS` | Base polling interval for other watches. Checks can slow down for distant shows. | `60` |
| `DISTRICT_SEAT_POLL_SECONDS` | Interval for District seat checks with a feed or browser. | `15` |
| `BOOKMYSHOW_FEED_URL`, `DISTRICT_FEED_URL` | Optional HTTPS endpoints for monitoring each platform. | Empty |
| `BOOKMYSHOW_FEED_TOKEN`, `DISTRICT_FEED_TOKEN` | Optional bearer tokens for those endpoints. | Empty |

Polling settings accept 15–3600 seconds. Public monitoring uses a minimum interval of 60 seconds. Sources can ask the bot to wait longer after an HTTP 403 or 429 response.

## Troubleshooting

| What you see | What to check |
| --- | --- |
| The bot exits with a token error. | Confirm the token from BotFather is in `TELEGRAM_BOT_TOKEN`. Check whether an environment variable overrides your `.env`. |
| Telegram returns HTTP 409. | Stop any other polling process using the same token and check whether a webhook is configured for that bot. |
| The show is **Unconfirmed**. | Check the movie title, theatre, date, and booking region. For BookMyShow, look for the exact show on seats.movie. For District, check the public movie listing for that region. |
| Booking is open but seats are **Unknown**. | Check the note on `/status` for a missing map, row, category, or price. For public District seat checks, verify that Playwright and the configured browser are installed. |
| An alert is late or missing. | Check that the watch is active and the alert type matches what you expect. Use `/status` to see the most recent source result and, as owner, `/health` to check worker activity and the queue. A completed worker cycle can include a source error. |

## Availability feeds

If you have an availability service, set `BOOKMYSHOW_FEED_URL` or `DISTRICT_FEED_URL` to its HTTPS endpoint. Give the endpoint URL without embedded credentials, a query string, or a fragment. Set the corresponding `*_FEED_TOKEN` for bearer authentication if your service requires it. The feed supplies monitoring data for that platform. If a feed check fails, the bot reports the result as unknown and retries the feed. The guided setup can still use public directories to help identify listings.

### Request

The bot sends an HTTPS `GET` with these query parameters.

| When | Parameters |
| --- | --- |
| Every request | `platform` (`bms` or `district`), `movie`, `city`, `theatre`, `date` (`YYYY-MM-DD`), `time` (`HH:MM` IST or `*`), `row` (row label or `*`), and `count` |
| Different booking region | `booking_region`. The `city` field still contains the user's locality. |
| Known provider IDs | `movie_ids` as a comma-separated list, `cinema_id`, and `session_id` when available |
| Watch preferences | `language`, `format`, `screen`, `seat_category`, `max_seat_price` in INR, `adjacent=true`, or comma-separated `nearby_rows`, as applicable |
| Setup pickers | `include_categories=true` or `include_rows=true` when the bot requests published category or row names |

### Response

Return a JSON object scoped to the requested movie, theatre, and date. `booking` is one of `waiting`, `open`, `sold_out`, or `unknown`. An `open` result requires a future `show_time` in `HH:MM` IST. Match the requested time when one is given. For `time=*`, return either one future show or the individual sessions matched by the request.

An example open result for two seats in row J at 19:30 follows.

```json
{
  "booking": "open",
  "show_time": "19:30",
  "session_id": "show-1930",
  "available_seats": ["J8", "J9"]
}
```

| Case | Response fields |
| --- | --- |
| Seat inventory | `available_seats` contains verified available seat labels for the requested row, `[]` for a checked row with zero seats, or `null` when inventory is unverified. For an all-row request, include `"row": "*"` in each open result. |
| Multiple sessions | Return a `shows` array of up to 200 individual result objects. Each item includes its own `booking`, concrete `show_time`, and distinct `session_id`. An empty `shows` array can use top-level `booking` set to `waiting` or `unknown`. |
| Exact session and show filters | For `open` or `sold_out`, echo the requested `session_id` when present. Include the actual `language`, `format`, and `screen` when the watch filters by them. |
| Adjacent seats | For `adjacent=true`, include `adjacent_groups` as arrays of labels also present in `available_seats`. Each group stays in one row and splits at aisles or gaps. Use `[]` when positions were checked and yielded no groups. |
| Seat category and pickers | Echo the verified `seat_category` for category-filtered inventory. For `include_categories=true`, return names in `seat_categories`. For `include_rows=true`, return labels in `seat_rows` for the requested category and screen. With `shows`, put each show's row labels in that item. |
| Price ceiling | Supply per-seat INR prices in `seat_prices` keyed by seat label, or `seat_price` if all seats in that result share the same price. |
| Nearby rows | Return `nearby_groups` with entries containing a `row` and a contiguous `seats` array of exactly `count` labels. Optional fields include `seat_category`, `row_distance`, `center_distance`, and `price` in INR for the group. For a price ceiling, provide `seat_prices` or `seat_price` on the group. Use `[]` after checking and finding no groups. Omit the field if nearby rows could not be checked. |
| Opening schedule or booking link | For `waiting`, `booking_opens_at` is an optional ISO 8601 timestamp with a timezone offset. `booking_url` is an optional HTTPS link on the selected booking platform. |

## Repository and tests

```text
bot.py               Command-line launcher
bms_bot/             Bot runtime, Telegram views, and watch setup
  providers/         BookMyShow, District, and shared source code
tests/               Automated tests
```

Run the test suite from the repository root.

```powershell
python -m unittest -v
```

The tests use simulated Telegram responses and representative provider data. They cover watch setup, filters, session and seat alerts, retries, and worker recovery. See the [MIT license](LICENSE).
