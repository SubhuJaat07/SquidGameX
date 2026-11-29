# SquidGameX
A telegram api based link service for lua scripts

Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_WEBHOOK_SECRET` in your deployment's secret settings. Revoke the previously committed bot token in BotFather. Register the webhook with Telegram using the same value for `secret_token`.

Mount a writable persistent directory as `STATE_DIR` (defaults to the working directory). On first use the service imports existing `blocked.json` and `users.json` there into SQLite. Keep the SQLite file on the same persistent volume across restarts and Gunicorn workers. To enable opt-in tracking from a trusted server, configure `TRACKING_SECRET` and send it in the `X-Tracking-Secret` header. Keep this secret on the server.
