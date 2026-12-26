# PrintShare Integrations

Official open-source plugins, printer bridges, Home Assistant automations, bookmarklets, and AI agent MCP tools for **[PrintShare](https://printshare.app)** — the photo-first 3D printing social app with interactive 120Hz `.3mf`/`.stl`/`.glb` previews and a smart Filament Shelf.

Every tool below authenticates with your personal token (`ing_...`) found in **PrintShare → Profile → Printer, Slicer & Agent MCP Setup**.

## What's inside

| Integration | Folder | What it does |
| :--- | :--- | :--- |
| **Bambu Lab Bridge** | [`bambu-bridge/`](./bambu-bridge) | Auto-posts finished Bambu prints with plate previews and auto-syncs loaded AMS / AMS 2 Pro trays to your Filament Shelf. |
| **OrcaSlicer Plugin** | [`orcaslicer-plugin/`](./orcaslicer-plugin) | One-click & automatic post-on-print sharing directly inside OrcaSlicer, plus a standalone `.3mf` CLI. |
| **Home Assistant** | [`home-assistant/`](./home-assistant) | YAML package for `ha-bambulab` to auto-post finished prints to PrintShare. |
| **AI Agents (MCP Server)** | [`mcp-server/`](./mcp-server) | Model Context Protocol server for Claude Code, Cursor, Claude Desktop, T3 Code, and Antigravity: share 3D models + prompts, manage your Filament Shelf in bulk, check stock before printing, and sync Bambu AMS trays. |
| **MakerWorld / Printables Bookmarklet** | [`bookmarklet/`](./bookmarklet) | 1-click browser bookmarklet to share models you find online. |
| **OctoPrint, Klipper & Custom Webhooks** | [`WEBHOOKS.md`](./WEBHOOKS.md) | Ready-to-paste webhook snippets for OctoPrint, Moonraker/Klipper, PrusaConnect, and `curl`. |

## Quick MCP setup (AI Agents)

```bash
git clone https://github.com/mgalpert/printshare-integrations.git
cd printshare-integrations/mcp-server
npm install && npm run build
```

Then point your MCP client at `node /path/to/printshare-integrations/mcp-server/dist/index.js` with `PRINTSHARE_TOKEN=ing_...` (see [`mcp-server/README.md`](./mcp-server/README.md) for Claude Code, Cursor, Claude Desktop, T3 Code, and Antigravity snippets).

## License

MIT
