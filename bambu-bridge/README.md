# Bambu Lab Auto-Post & AMS Filament Sync Bridge

Runs alongside [`bambu-pp-cli`](https://github.com/mgalpert/bambu-pp-cli) to:
1. **Automatically share finished Bambu Lab prints** (with plate previews and print time) to your PrintShare feed.
2. **Automatically sync your loaded AMS / AMS 2 Pro trays** (RFID material, exact color hex, slot, and remaining %) to your PrintShare Filament Shelf whenever the bridge starts or a print starts/finishes.

## Requirements

- `bambu-pp-cli` configured for your printer
- `jq` and `curl`
- Your personal PrintShare token (`ing_...`) from **PrintShare → Profile → Printer, Slicer & Agent MCP Setup**

## Quick start

```bash
PRINTSHARE_URL=https://api.printshare.app \
PRINTSHARE_INGEST_TOKEN=ing_your_token_here \
PRINTSHARE_PRINTER_NAME="Bambu Lab H2C" \
./bambu-pp-bridge.sh
```

Any extra arguments are passed directly to `bambu-pp-cli` (for example `--printer office` or `--host 192.168.1.50`).

### Environment variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `PRINTSHARE_URL` | required | Your PrintShare API base URL (e.g. `https://api.printshare.app`) |
| `PRINTSHARE_INGEST_TOKEN` | required | Personal `ing_...` token from PrintShare Setup |
| `PRINTSHARE_PRINTER_NAME` | empty | Optional prefix for AMS slot labels (e.g. `H2C` → `H2C AMS 1`) |
| `SYNC_AMS` | `1` | Set to `0` to disable automatic AMS tray sync |
| `PRINTSHARE_BRIDGE_DIR` | `~/.local/state/printshare-bridge` | Local outbox & retry queue directory |
