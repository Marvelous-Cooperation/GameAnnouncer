# GameAnnouncer

A Discord bot that tracks upcoming game releases and announces them on launch day. It automatically pulls high-profile games from IGDB and Steam's most wishlisted list, and lets users manually add specific games to watch.

## Features

- **Auto-tracking** — pulls upcoming games daily from IGDB (by hype score) and Steam (by wishlist count)
- **Manual tracking** — add any game by name with `/watch`
- **Launch announcements** — posts an embed with cover art on the day a tracked game releases
- **Weekly digest** — automatically posts the full watch list every Friday at 6pm EST
- **Review milestones** — shouts out tracked games that reach Overwhelmingly Positive on Steam after launch
- **Sleeper hits** — spots games *not* on the watch list that hit Overwhelmingly Positive within a month of release
- **Deduplication** — games appearing in both IGDB and Steam are shown only once
- **Club website feed** — pushes the watch list and recent multiplayer/co-op releases to the LANMinds site (optional)
- **LAN game tracking** — during a club LAN, records which games the RSVP'd attendees play and sends per-game totals to the site (optional)

## Commands

| Command | Description | Permission |
|---|---|---|
| `/watch <game>` | Add an upcoming game to the watch list by name (already-released games are rejected) | Everyone |
| `/unwatch <game>` | Remove one game from the watch list (pick its exact name from the suggestions) | Everyone |
| `/watchlist` | Show all watched games sorted by release date | Everyone |
| `/setchannel [#channel]` | Set the channel for announcements | Manage Channels |
| `/syncgames` | Manually sync latest games from IGDB + Steam | Manage Server |
| `/testannounce` | Preview what a launch announcement looks like | Manage Server |
| `/lanstatus` | Check LAN game tracking for the current or next club event | Manage Server |
| `/help` | List all commands | Everyone |

## Watch List Tags

- 🔥 — Auto-tracked from IGDB (high hype score)
- 🎮 — Auto-tracked from Steam (most wishlisted)
- 📌 — Manually added via `/watch`

## Release Dates

- Every tracked game's date is re-read from IGDB on each sync (manual `/watch` adds included), and Steam's date wins when it is more exact
- When only the year, quarter or month is known (IGDB files a "2026" release as Dec 31), the watch list and the club site show just the year. These games sort after every dated game that year and are never announced as launched until a real date appears

## Setup

### 1. Create a Discord Application

1. Go to [discord.com/developers/applications](https://discord.com/developers/applications) and create a new application
2. Go to **Bot** → click **Reset Token** and copy your token
3. Under **Privileged Gateway Intents**, enable **Message Content Intent**, **Presence Intent** and **Server Members Intent** (the last two are needed for LAN game tracking; the bot won't connect if they are off)

### 2. Get IGDB Credentials

1. Go to [dev.twitch.tv/console](https://dev.twitch.tv/console) and register a new application
2. Set the OAuth Redirect URL to `http://localhost` and category to **Application Integration**
3. Copy the **Client ID** and generate a **Client Secret**

### 3. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your values:

```
DISCORD_TOKEN=your_discord_bot_token
IGDB_CLIENT_ID=your_twitch_client_id
IGDB_CLIENT_SECRET=your_twitch_client_secret
HYPE_THRESHOLD=50
```

`HYPE_THRESHOLD` controls how hyped a game needs to be on IGDB to be auto-tracked. Lower = more games, higher = only the biggest titles.

Optional, for the club website:

```
WEBSITE_PUSH_URL=https://lanminds.club/api/gameannouncer
WEBSITE_PUSH_KEY=same_value_as_the_site_GAMEANNOUNCER_KEY
RECENT_MP_DAYS=180          # how far back "new to try" releases go
RECENT_MP_MIN_HYPES=10      # a game qualifies with this many IGDB hypes...
RECENT_MP_MIN_RATINGS=5     # ...or this many IGDB ratings
LAN_TRACKING=1              # set to 0 to turn off LAN game tracking
LAN_RAW_KEEP_DAYS=3         # raw LAN samples are deleted this many days after the event at the latest
```

### 4. Install Dependencies

```bash
pip install -r requirements.txt
```

### 5. Invite the Bot

In the Discord Developer Portal, go to **OAuth2 → URL Generator** and select these scopes and permissions:

- Scopes: `bot`, `applications.commands`
- Permissions: Send Messages, Embed Links, Read Message History

Open the generated URL in your browser to add the bot to your server.

### 6. Run

```bash
python bot.py
```

Once running, use `/setchannel` in Discord to set where announcements should be posted.

## Hosting

The bot is designed to run continuously. [Railway](https://railway.com) is recommended for free cloud hosting — connect your GitHub repo and add the environment variables in the Railway dashboard.

## How It Works

- **Daily at 12:00 UTC (8am Eastern) and on startup** — syncs IGDB and Steam for new/updated games, refreshes the release date of every tracked game, announces any games launching that day
- **Every Friday at 6pm EST** — syncs and posts the full watch list to the announcement channel
- **Every 6 hours** — checks Steam reviews for tracked games that just launched, and scans Steam's Popular New Releases for untracked games that hit Overwhelmingly Positive within `SLEEPER_HIT_WINDOW_DAYS` (default 30) of release. Both require at least `REVIEW_MILESTONE_MIN_REVIEWS` reviews (default 900; Steam itself grants the label at 500). Each game is announced once
- **Club website** — after each sync the bot pushes the watch list plus popular PC multiplayer, co-op and MMO releases from the last `RECENT_MP_DAYS` days. The site shows the ones released since the previous LAN as "New to try"
- **During a club LAN** — the bot reads the event window and confirmed (non-waitlist) attendees from the site, then every 5 minutes notes which games those attendees are "Playing" in Discord. Only game names are recorded, and only per-game totals (players, minutes) go to the site. Waitlisted members, non-attendees and non-game statuses are ignored, and the raw samples are deleted once the event's final totals are sent, or `LAN_RAW_KEEP_DAYS` (default 3) after the event ends if the site can't be reached. An event's tracking stops for good once its totals are final
- Game data is stored in a local SQLite database (`games.db`, or the path in `DB_PATH`). On Railway, put `DB_PATH` on a mounted volume, or the database is reset on every deploy
- A scheduled job that hits an error logs it and runs again at its next time, instead of stopping
- IGDB images (artwork/cover) and Steam header images are embedded in announcements

## Tests

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

The tests use a throwaway database and never contact Discord, IGDB, Steam or the club site.
