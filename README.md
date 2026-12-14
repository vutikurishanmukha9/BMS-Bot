# Movie Ticket Watch

A Telegram bot for monitoring tickets by movie, city, theatre, date, showtime and seat row. It alerts you when bookings first open, when the row first has your requested number of seats, and when that number becomes available again after a confirmed shortage. Watches and pending alerts survive a restart.

You can enter any Indian city, town, village or theatre, and any film language. Live coverage depends on the booking source. A cinema without an online listing or a connected feed cannot provide booking or seat alerts.

## Platform coverage

| Platform | Booking checks | Exact row checks |
| --- | --- | --- |
| District | The public city movie page is checked for the selected date. The bot follows published language links when needed and can confirm whether a matching show is bookable or sold out. An absent show is reported as unconfirmed. | The browser reads seat numbers from a verified show’s public seat-selection page. A configured seat data feed takes precedence. |
| BookMyShow | The bot reads BookMyShow listings published on the public seats.movie cinema page. If seats.movie omits a showtime that appears on BookMyShow, the bot cannot use that showtime for alerts. | The bot reports available seat numbers when seats.movie has a current BookMyShow seat map for the show. |

Direct BookMyShow requests returned HTTP 403 during testing, so the bot uses the public seats.movie pages. District offers a personal-use connector for supported clients and directs product integrations to its partner team. See the [seats.movie coverage notes](https://seats.movie/support) and [District connector documentation](https://studio.district.in/mcp/).

## Run on Windows

1. Create a Telegram bot by sending `/newbot` to [BotFather](https://t.me/BotFather).
2. Run `Copy-Item .env.example .env`. Edit `.env` and set `TELEGRAM_BOT_TOKEN` and a private `BOT_PASSPHRASE` of at least 16 characters. Keep the token local.
3. For District seat maps, run `python -m pip install playwright`. The default on Windows uses Microsoft Edge in a separate headless session. If using bundled Chromium instead, run `python -m playwright install chromium` and set `DISTRICT_BROWSER=chromium` in `.env`. `DISTRICT_BROWSER=off` runs District listing checks without a browser.
4. From this folder, run `python bot.py --supervise` with Python 3.10 or later. This mode restarts the bot if a monitoring or delivery worker fails. Use `python bot.py` for a single run. The bot stores its state in `data/watches.sqlite3`. Keep one copy running on an internet-connected machine for continuous monitoring.
5. Open your bot in Telegram and send `/start YOUR_PASSPHRASE` in a private chat. The first chat to enter the correct passphrase becomes the owner.

## Telegram commands

Send `/watch` in Telegram. Choose the platform and enter the movie and city, town or village. The bot immediately lists theatres published for that area. Tap a theatre or choose **Type theatre name** if yours is missing. District puts theatres listing your movie first when its directory includes that information. Choose a date, showtime, row and seat count, then review the summary and tap **Save watch**. Use **Back** to correct an answer or `/cancel` to discard the draft. Send `/watch` again to resume an unfinished setup.

At **Which seat row?**, choose **Any row, any seat** to watch the entire show for the number of seats you request. Seats can be in different rows. Turn on **Seats together** to require a contiguous group in one row. A selected category and price ceiling also apply to this option. To update a saved watch, use **Change seats → Seat row**.

To start from an exact show, send `/watch` followed by its BookMyShow or District **seat-selection link**, or paste the link at the first prompt. The bot takes provider IDs from the link and fills in details it can verify. For District links without a location or date, enter those when prompted. If the public listing has yet to verify the linked session, the review screen says so. A confirmed selection remembers published movie and cinema IDs when available.

On the review screen, tap **Preferences** to filter by language or screening format, or to require seats together. **Any language** is the default. To filter, type the language as it appears on the listing. The seats-together option uses seat-map positions to find a contiguous group within the row. An aisle or gap breaks the group. The bot reports unknown when the source lacks the position data it needs.

Before entering a row, tap **Choose seat category**. The bot offers the category names published for the selected show or available sampled shows on that date. You can also type the name printed on the booking page, such as `Balcony` or `Lower Balcony`. Edit it later under **Change seats → Seat category**. A category can differ by theatre, screen, or showtime. **Any category** lets any one category qualify, and seats from duplicate rows or separate categories are counted separately. If a named category or row cannot be checked, the bot shows it as unverified.

For a complex with several screens, tap **Choose screen** on the showtime or row prompt. The picker shows published screen names alongside sample times, languages and formats. Pick a screen or **All matching screens**. After selecting a category, tap **Browse rows** to pick a published label for that selection. Typing a screen or row works when its map is still pending. The review screen shows the booking region the bot will query, including canonical names such as **Vizag (Visakhapatnam)**.

Under **Preferences → Alert types**, choose **Booking opens**, **My seats are available**, or **Both**. A **Price ceiling** sets the maximum published price in INR per seat for preferred and nearby seat alerts. The bot reports availability as unverified when the price needed to confirm a qualifying seat is missing. Published prices may exclude fees.

Tap **Preferences → Nearby rows** to opt in to alternatives. Enter `H-K` or a list such as `H, I, K`. If the preferred row has too few suitable seats for a show, the bot can suggest up to three contiguous groups in those rows. It ranks groups by proximity to the preferred row, position within the row, then published total price. Use **Change seats** on a watch card to edit these settings. Send `Off` to disable nearby suggestions.

At the date step, tap a date on the calendar or use the arrows to browse months. **Today** and **Tomorrow** use India Standard Time.

At the showtime step, tap a published time from the selected cinema and date. The bot uses times from your configured availability feed when it has them. Times use the 24-hour clock in IST. Choose **Any showtime** to watch the whole date, or use **Pick a time** to choose an hour and minute when a time is missing.

```text
/watch
/cancel
/list
/status 1
/edit 1
/pause 1
/resume 1
/stop 1
/clear
```

Use the watch number from `/list`, or tap a watch button to open its status. **More watches** opens the next page. The status card has **Edit**, **Pause** and **Resume** buttons as applicable. Editing keeps the watch number. Pause stops checks and clears queued alerts for that watch. Resume schedules a fresh check. After you remove all your watches, the next watch starts at #1.

Use `/clear` and confirm to delete eligible recent messages in your private chat. It includes messages the bot recorded and checks the latest 100 message IDs for earlier untracked messages in the same chat. To clear a larger recent range, reply to the oldest message you want to remove with `/clear`. Telegram gives bots a 48-hour deletion window. To delete the entire history for both sides, use **Clear History** in the Telegram app.

The theatre picker uses [seats.movie](https://seats.movie/) for BookMyShow and [District](https://www.district.in/) for District. Showtime verification happens after you pick the date. If you typed the theatre, the bot can suggest a matching listing for you to confirm. For BookMyShow, the full subtitle after a colon can match when it belongs to just one movie at the selected cinema on that date. If the booking provider lists your theatre under a nearby city or spells the locality differently, tap **Search another region** and enter the provider’s spelling. The watch keeps the locality you originally entered. You can also paste a BookMyShow cinema or seat-selection link, a seats.movie cinema or show link, or a District movie link for that booking region. Add one watch per platform to track both.

Use **Watch by name** if the public listing is missing or unavailable. Enter the title and theatre as they appear on the source. The bot checks for a unique listing as the directory updates and then checks the show and row. An absent listing appears as unconfirmed and never triggers a sold-out or availability alert. With a configured feed, use **Skip link** to send the selection straight to the feed.

District’s public source checks the selected movie, region and date. The time picker combines published times across matching languages. Monitoring checks District’s eligible language listings so simultaneous sessions stay distinct. Exact-session watches can stop once the linked session is verified. District alerts link to the show’s booking page when the listing supplies the session details. With a configured availability feed, the link is optional.

`/status` shows whether the source found the show, its booking and row statuses, the latest check, and the last verified result. If a check fails, the card labels previous showtimes as last known. Each watch ends when its selected showtime begins or, for **Any showtime**, at the end of the date in IST.

BookMyShow and District watch cards report how many bookable shows have had their seat maps checked. Individual show entries include confirmed seat numbers and explain when a map, row, category, or price cannot be verified. The District browser reads the visible map without selecting seats or making bookings.

The bot checks new watches immediately. For **Booking opens** and **Both** watches, it prioritizes unopened shows even when the show date is far away. By default it checks about every minute on public listings or every 15 seconds with a configured availability feed. Once the source confirms booking is open, the bot queues the Telegram alert for immediate delivery before checking the public seat maps. Real delivery time also depends on when the source publishes the listing, network conditions, and provider rate limits.

The bot groups due watches by source page and reuses recent responses for up to 45 seconds. By default, District browser seat alerts and BookMyShow watches still waiting for suitable seats are checked about once a minute, even for distant shows. Each public seat check reads up to three matching seat maps and rotates through the remaining shows. Booking-only watches skip seat maps. The bot tracks each provider session separately, including sessions that share a start time. It alerts when a session first qualifies for your seat preferences and after a confirmed restock. Failed checks preserve the last confirmed state used to detect changes.

Alerts expire when their show starts. After a delivery delay of more than two minutes, the bot waits for a fresh seat check before sending a seat alert. A failed recipient does not hold up other chats. Telegram rate limits can pause the entire delivery queue.

The owner can send `/health` to see the most recent completed monitoring and delivery cycles, the pending alert count, and the oldest recorded alert age. A completed cycle can include a provider that reported an error. Use a watch’s status card to see its latest source result.

## Invite beta users

1. Activate the owner chat first with the private bot passphrase.
2. Set `BOT_BETA_INVITE_CODE` in `.env` to a separate code of at least 16 characters and restart the bot. Leave this setting empty to disable new beta signups. Previously invited chats retain access.
3. Send a tester the bot username and the invite code. They can sign up with `/start YOUR_BETA_INVITE_CODE` in a private chat.

Each chat has its own watch numbers, drafts, alerts and chat clearing. The bot reuses recently fetched BookMyShow seat maps across matching watches and evaluates each chat's seat preferences separately. Run one bot process with a persistent SQLite database so all chats keep their watches and pending alerts across restarts.

## Connect a live availability feed

The bot can read an HTTPS feed for each platform. Set `BOOKMYSHOW_FEED_URL` or `DISTRICT_FEED_URL` to an endpoint you have access to. Set the corresponding `*_FEED_TOKEN` if the endpoint uses bearer authentication. The configured feed takes precedence over public pages and seat maps for that platform, and must use current data for the requested selection. This project includes the client and the contract below.

With a District feed, watches set to **My seats are available** or **Both** check row availability every 15 seconds by default. `/status` shows confirmed seat labels. For a watch requesting one seat, the bot queues an alert when the feed first reports a qualifying seat and again when seats return after a confirmed shortage. `DISTRICT_SEAT_POLL_SECONDS` accepts 15–3600 seconds. Use an interval your feed supports.

The bot sends one GET request for a selection. Query parameters are `platform`, `movie`, `city`, `theatre`, `date`, `time`, `row`, and `count`. `city` contains the user’s locality. If the user selected a different booking region, the request also includes `booking_region`. Return `booking` as `waiting`, `open`, `sold_out`, or `unknown`, scoped to the selection. When `time=*`, return a future show on that date and prefer a show with enough seats in the requested row. For `open`, return a concrete `show_time` in `HH:MM` IST and either an `available_seats` array belonging to the requested row of that show or `null` if the row could not be checked. An empty array means the source checked the row and found zero seats.

When `row=*`, return available seats across the show, subject to any requested category. Include `"row": "*"` in each open result to confirm that scope. For a request with `adjacent=true`, each group must come from a single row and an uninterrupted block of seats.

If a watch sets preferences, the request includes `language`, `format` or `adjacent=true` as applicable. For a filtered watch, include the actual `language` and `format` needed to verify the match. For adjacent seats, include `adjacent_groups` as an array of contiguous groups of available seat labels. Split groups at aisles or unavailable seats. Supply an empty array when the feed checked the seat positions and found no available seats.

The request can include `movie_ids` as a comma-separated list, `cinema_id`, and `session_id`. When a watch pins a session, confirm its `session_id` in any `open` or `sold_out` response. A feed can also return a `shows` array of individual results with distinct `session_id` values and concrete `show_time` values for per-session monitoring. The single-show response still works.

For a waiting show, `booking_opens_at` may contain the provider’s announced opening timestamp in ISO 8601 with a time zone. The poller prioritizes the watch as that time approaches.

When the request includes `nearby_rows`, return `nearby_groups` if the feed inspected alternate rows. Each entry contains `row` and a verified contiguous `seats` array of the requested size. It may include `row_distance`, `center_distance`, and `price` in INR for the whole group. Use an empty array for a confirmed shortage and omit the field when nearby rows could not be verified.

When the request includes `seat_category`, return the verified `seat_category` name with the row inventory. Each nearby group can supply its own `seat_category`. If a response lists multiple categories, the primary row inventory must identify the one it belongs to. Names should come from the selected show, since categories can differ between screens. For `include_categories=true`, supply the published names as `seat_categories` on the response or individual shows.

When the request includes `screen`, echo the verified `screen` on each matching show. For `include_rows=true`, return `seat_rows` as the published row labels for the requested screen and category, and identify the screen and category in the result when requested. For `max_seat_price`, supply `seat_prices` as a map from seat label to published INR price, or `seat_price` when all returned seats have the same price. Use the same fields within nearby groups if they should qualify under a price ceiling.

```json
{
  "booking": "open",
  "show_time": "19:30",
  "language": "Telugu",
  "format": "IMAX 3D",
  "available_seats": ["J8", "J9"],
  "adjacent_groups": [["J8", "J9"]],
  "booking_url": "https://in.bookmyshow.com/"
}
```

`booking_url` is optional and must point to the selected platform. A request failure is surfaced as unknown and retried. `BOOKING_POLL_SECONDS` sets the interval for opening alerts while a show is unconfirmed or waiting. `POLL_SECONDS` sets the regular interval for other checks. Both accept 15–3600 seconds. Public pages have a 60-second minimum. The bot pauses requests to a source after HTTP 403 or 429, honoring a longer `Retry-After` value in seconds.

## Repository layout

```text
bot.py               Command-line launcher
bms_bot/             Bot runtime, Telegram views, and watch setup
  providers/         BookMyShow, District, and shared source code
tests/               Automated tests
```

## Verify locally

```powershell
python -m unittest -v
```

The tests cover listing filters, seat-map rotation and caching, aisle handling, restock alerts, watch editing, beta chat isolation, and retrying saved alerts after a Telegram failure. They use representative source responses and simulated Telegram delivery.
