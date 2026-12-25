# Civil Services YouTube Tracker

One GitHub workflow, started every 10 minutes by a small Google timer, does two jobs:
- **Telegram alerts** for new long videos and live streams from the channels in `channels.csv`. Shorts are never included.
- **A dashboard** (`docs/index.html`, served by GitHub Pages) for comparing brands and exams.

Files in the repo:
| File | What it is |
|---|---|
| `collector.py` | Fetches new uploads and stats, sends the alerts, saves the data |
| `channels.csv` | The channels to track: name, channel ID, brand, exams |
| `docs/index.html` | The dashboard page |
| `news.py` | Finds exam relevant news, about every 30 minutes. The rules are in `TOPICS` and `NOISE` at the top |
| `sources.csv` | The government, newspaper and TV sources it reads. Add or remove a line to change them |
| `docs/plan.csv` | Owner and monthly view target for each Drishti channel. Optional, and public like the rest of the repo |
| `docs/rivals.csv` | The rivals each Drishti channel is judged against. `rival` counts towards status, `leader` is only shown |
| `.github/workflows/alerts.yml` | The job itself, plus a backup schedule |
| `timer/Code.gs` | The timer. Runs in Google Apps Script, not on GitHub |

All saved data, including the bot's memory of which alerts it has sent, lives on a separate **`data`** branch that the workflow replaces on every run. The `main` branch only changes when you edit it.

Alert types: 🎥 New video · ⏰ Live (or premiere) scheduled, with time in IST · 🔴 LIVE NOW, with viewer count · 🎬 Premiere now · 🚀 Breakout · 📣 Exam update that 2 or more brands covered and Drishti has not. Each alert ends with brand and exam hashtags, such as `#Drishti #UPPCS`, so you can tap a tag in Telegram to filter.

## Setup

### 1. Telegram bot
In Telegram, open **@BotFather**, send `/newbot`, and copy the token. Open your bot and press **Start**. To get your chat ID, open **@userinfobot** and press **Start**; it shows your **Id**, which is not your phone number.

### 2. YouTube Data API key (free)
1. Go to console.cloud.google.com, create a project, then open **APIs & Services → Library → YouTube Data API v3 → Enable**.
2. Open **APIs & Services → Credentials → Create credentials → API key** and copy the key.
3. Optional: click the key and restrict it to **YouTube Data API v3**.

It uses about 3,000 of the 10,000 free daily units.

### 3. Secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**. Add three:
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `YOUTUBE_API_KEY`

### 4. Dashboard
Repo → **Settings → Pages**: choose Source **Deploy from a branch**, Branch **main**, Folder **/docs**, then save.
The dashboard is at `https://<username>.github.io/<repo>/`.

### 5. Timer
GitHub often delays or skips its own schedule, so a Google Apps Script starts the job instead.
1. On GitHub: **Settings → Developer settings → Fine-grained tokens → Generate new token**. Choose **Only select repositories** and pick this one. Under **Repository permissions** set **Actions: Read and write**. Copy the token and note its expiry date.
2. At script.google.com, create a project and paste in `timer/Code.gs`.
3. **Project Settings → Script properties → Add**: name `GITHUB_TOKEN`, value the token. Never put it in the code, the repo or a chat.
4. Run `setup` once and approve the permission request. A new run should appear in the Actions tab within a minute.

To stop it, run `stopTimer`. If the token expires, Google emails you that the script failed.

### 6. Start
**Actions → YouTube tracker → Run workflow.** The first run sends only "✅ Tracker is on". It also loads the last 60 days of uploads, which can take a few minutes.

## What the dashboard measures
- **Tracked views**: new views on long videos and lives from the last 60 days. When two readings fall either side of midnight, the views are split across the two days by usual viewing hours.
- **All views**: every view on the channel, Shorts and older videos included, from YouTube's lifetime count.
- **Median at 24h**: the middle upload's views 24 hours after it went up.
- **Usual**: a channel's median at 24 hours, with videos and lives kept apart. 2× means twice a normal upload for that channel.
- **Exam**: read from the title. If the title names none, the channel's exam is used. A title naming two exams counts half in each.
- **Class and news stream**: a live longer than 25 minutes is a class, 25 minutes or less is a news stream.
- **Fit**: a syllabus judgement from 0 to 10 in the `FIT` table of `collector.py`. It is not a count of past questions.

Default period: the last 7 full days against the 7 before. Live streams are hidden when the data is over 30 minutes old.
All title rules sit together near the top of `collector.py` under "title rules". A change there applies to all 60 days on the next run.

## Everyday use
- **Add or remove a channel:** edit `channels.csv`. The `brand` column groups channels together, which is how Mrunal Patel and Sudarshan Gurjar sit under Unacademy and Dr Shivin under Sarrthi. The `exams` column takes one or more exams separated by `;`.
- **Home brand:** the brand highlighted on the dashboard is set by `const HOME = "Drishti"` in `docs/index.html`.
- **Pause everything:** Actions → YouTube tracker → ⋯ → **Disable workflow**.

## Testing on a PC
```
python collector.py --dry-run   # prints the alerts it would send; saves data to ./data-store
python collector.py --test      # sends a Telegram test message (needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
python collector.py --chat-id   # lists chat IDs of people who messaged the bot
```
