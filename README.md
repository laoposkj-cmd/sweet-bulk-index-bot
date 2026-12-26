# Sweet Bulk Index Bot (Render)

## Render settings
- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`

## Environment Variables
- `BOT_TOKEN`: Telegram bot token (keep secret)
- `WEBHOOK_SECRET`: random letters/numbers/underscore/hyphen
- `SETUP_KEY`: a separate private setup key

After deployment, open:
`https://YOUR-SERVICE.onrender.com/setup-webhook/YOUR_SETUP_KEY`

The bot checks URL HTTP responses. It does not guarantee Google indexing and cannot force Google to index third-party URLs.
