# Home Assistant Integration for PrintShare

Automatically posts finished Bambu Lab prints to your PrintShare feed using Home Assistant and the [`ha-bambulab`](https://github.com/greghesp/ha-bambulab) integration.

## Setup

1. Save `home-assistant-automation.yaml` as `/config/packages/printshare.yaml`.
2. Enable packages in `/config/configuration.yaml`:
   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
3. Add your webhook URL and personal token (from **PrintShare → Profile → Printer, Slicer & Agent MCP Setup**) to `/config/secrets.yaml`:
   ```yaml
   printshare_webhook: "https://api.printshare.app/v1/ingest/webhook"
   printshare_token: "ing_your_token_here"
   ```
4. Replace `my_printer`, `printer_name`, and `ha_url` inside `printshare.yaml`, then restart Home Assistant.
