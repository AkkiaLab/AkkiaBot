# `op run --env-file` template for `scripts/grafana_sync.py notifications` and
# `routes` (signed webhook and Gotify alert contact points,
# docs/observability.md §5.1). Points at the stack that evaluates the
# production rules (item prod-grafana; staging and production currently share
# one stack, §2). The webhook endpoint and its HMAC secret come from the
# 1Password item grafana-webhook, the Gotify URL and application token from
# prod-alert-gotify (vault AkkiaBot).
GRAFANA_URL=op://AkkiaBot/prod-grafana/grafana_url
GRAFANA_SA_TOKEN=op://AkkiaBot/prod-grafana/grafana_sa_token
GRAFANA_DISPATCH_WEBHOOK_URL=op://AkkiaBot/grafana-webhook/relay_url
GRAFANA_DISPATCH_HMAC_SECRET=op://AkkiaBot/grafana-webhook/hmac_secret
GRAFANA_ALERT_GOTIFY_URL=op://AkkiaBot/prod-alert-gotify/url
GRAFANA_ALERT_GOTIFY_TOKEN=op://AkkiaBot/prod-alert-gotify/app_token
