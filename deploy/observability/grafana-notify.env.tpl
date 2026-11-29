# `op run --env-file` template for `scripts/grafana_sync.py notifications` and
# `routes` (signed webhook and Telegram alert contact points,
# docs/observability.md §5.1). Points at the stack that evaluates the
# production rules (item prod-grafana; staging and production currently share
# one stack, §2). The webhook endpoint and its HMAC secret come from the
# 1Password item grafana-webhook, the Telegram alert bot and chat from
# prod-alert-telegram (vault AkkiaBot).
GRAFANA_URL=op://AkkiaBot/prod-grafana/grafana_url
GRAFANA_SA_TOKEN=op://AkkiaBot/prod-grafana/grafana_sa_token
GRAFANA_DISPATCH_WEBHOOK_URL=op://AkkiaBot/grafana-webhook/relay_url
GRAFANA_DISPATCH_HMAC_SECRET=op://AkkiaBot/grafana-webhook/hmac_secret
GRAFANA_ALERT_TELEGRAM_BOT_TOKEN=op://AkkiaBot/prod-alert-telegram/bot_token
GRAFANA_ALERT_TELEGRAM_CHAT_ID=op://AkkiaBot/prod-alert-telegram/chat_id
