name: news-alerts

on:
  schedule:
    - cron: "*/5 * * * *"
  workflow_dispatch: {}

concurrency:
  group: news-alerts
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - name: Restore state
        uses: actions/cache/restore@v4
        with:
          path: news_state.json
          key: news-state-${{ github.run_id }}
          restore-keys: news-state-
      - name: Run one check
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
        run: python3 news_alerts.py --once
      - name: Save state
        if: always()
        uses: actions/cache/save@v4
        with:
          path: news_state.json
          key: news-state-${{ github.run_id }}
