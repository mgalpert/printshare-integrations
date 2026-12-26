#!/usr/bin/env node
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { loadConfig } from "./config.ts";
import { createServer } from "./server.ts";

// Standard output carries the protocol, so anything for people has to go to standard error.
try {
  await createServer(loadConfig()).connect(new StdioServerTransport());
} catch (error) {
  console.error(`printshare-mcp: ${(error as Error).message}`);
  process.exit(1);
}
