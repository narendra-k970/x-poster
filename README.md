# X (Twitter) Auto Poster

Topic-based automated X (Twitter) poster using **Official X API v2** + **Google Gemini API**.
Configured for **~30 text tweets/day** (no links, so each tweet uses the standard `$0.015` text-post rate = ~`$0.45/day` or ~`$13.50/month`).

## 1. API Keys Setup

1. **X (Twitter) Official API (`console.x.com` / `developer.x.com`):**
   - Create/open your App -> **User authentication settings** -> set App permissions to **Read and write**.
   - Generate/Regenerate and copy:
     - `X_API_KEY`
     - `X_API_SECRET`
     - `X_ACCESS_TOKEN`
     - `X_ACCESS_TOKEN_SECRET`
   - Add Pay-Per-Use credits in `console.x.com` (e.g., `$15` covers ~1,000 text tweets = ~1 month at 30/day).

2. **Google Gemini API (`aistudio.google.com/apikey`):**
   - Create a free API key and copy it as `GEMINI_API_KEY`.

## 2. Topics Customize Karein

Edit `topics.json` to set your own `topics`, `language` (e.g. `English` or `Hinglish`), `tone`, and `styles`.
Keep `"include_links": false` so X does not charge the `$0.20` link rate.

## 3. Local Test (Dry Run)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# Edit .env with your keys

# Test without posting to X:
python bot.py --dry-run
```

To run continuously from your PC between 7:00 AM and 9:00 PM (2 tweets/hour = every 30 minutes):

```powershell
python bot.py --loop --interval-minutes 30 --start-hour 7 --end-hour 21
```

## 4. 24/7 Cloud Automation (GitHub Actions — Free)

1. Push the `x-auto-poster` folder as a **Private** GitHub repository.
2. Go to **Repo Settings -> Secrets and variables -> Actions -> New repository secret** and add:
   - `X_API_KEY`
   - `X_API_SECRET`
   - `X_ACCESS_TOKEN`
   - `X_ACCESS_TOKEN_SECRET`
   - `GEMINI_API_KEY`
3. Go to the **Actions** tab and enable workflows. You can click **Run workflow** to test immediately; after that it will automatically post **30 tweets/day**.
