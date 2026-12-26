import { homedir } from "node:os";
import path from "node:path";

export interface Config {
  /** Where the API lives, without a trailing slash or `/v1`. */
  serverUrl: string;
  /** Where people open posts. */
  webUrl: string;
  /** Null when not set up yet. The server still starts, so that the tools can explain what to do. */
  token: string | null;
  /** The only folders files are uploaded from. Null when not set: then the built-in rules alone decide. */
  allowedDirs: string[] | null;
}

const DEFAULT_SERVER_URL = "https://api.printshare.app";
/** The token never leaves this computer on the way to these, so plain http is fine for them. */
const LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]"];

/**
 * People paste whatever PrintShare shows them, so PRINTSHARE_TOKEN may be the token or the whole
 * webhook URL. A server named in that URL wins over PRINTSHARE_URL, since the token belongs to it.
 */
export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  // Config files with an unfilled "${PRINTSHARE_TOKEN}" pass it on literally.
  const get = (name: string): string => (env[name] ?? "").trim().replace(/^\$\{.*\}$/, "");
  const pasted = get("PRINTSHARE_TOKEN");
  const token = /[?&]token=([^&#\s]+)/.exec(pasted)?.[1] ?? pasted;
  const [source, address] = /^https?:\/\//i.test(pasted) ? ["PRINTSHARE_TOKEN", pasted] : ["PRINTSHARE_URL", get("PRINTSHARE_URL") || DEFAULT_SERVER_URL];
  const serverUrl = baseUrl(source, address);
  const { protocol, hostname } = new URL(serverUrl);
  if (protocol === "http:" && !LOOPBACK_HOSTS.includes(hostname) && !/^(1|true)$/i.test(get("PRINTSHARE_ALLOW_INSECURE_HTTP"))) {
    throw new Error(
      `${source} must start with https://, because http:// would send your token unencrypted. ` +
        "For a server on your own network, set PRINTSHARE_ALLOW_INSECURE_HTTP=1.",
    );
  }
  const webUrl = get("PRINTSHARE_WEB_URL");
  return {
    serverUrl,
    webUrl: webUrl ? baseUrl("PRINTSHARE_WEB_URL", webUrl) : webUrlFor(serverUrl),
    token: /^ing_[\w-]+$/.test(token) ? token : null,
    allowedDirs: allowedDirs(get("PRINTSHARE_ALLOWED_DIRS")),
  };
}

function baseUrl(name: string, value: string): string {
  // Errors never repeat the value, which may contain the token.
  if (!/^https?:\/\//i.test(value) || !URL.canParse(value)) {
    throw new Error(`${name} must start with http:// or https://, like ${DEFAULT_SERVER_URL}`);
  }
  const { origin, pathname } = new URL(value);
  return origin + pathname.replace(/\/v1(\/.*)?$/, "").replace(/\/+$/, "");
}

/** "api.example.com" serves "example.com"; any other server hosts the web app itself. */
const webUrlFor = (serverUrl: string): string => serverUrl.replace(/^(https?:\/\/)api\./i, "$1");

/** A list like PATH. Once it is set it restricts, so a list with nothing usable in it allows nothing. */
function allowedDirs(value: string): string[] | null {
  if (!value) return null;
  const dirs = value.split(path.delimiter).map((dir) => dir.trim().replace(/^~(?=$|[\\/])/, () => homedir()));
  const relative = dirs.findIndex((dir) => dir && !path.isAbsolute(dir));
  if (relative !== -1) {
    throw new Error(`PRINTSHARE_ALLOWED_DIRS must list whole paths, separated by "${path.delimiter}". Entry ${relative + 1} is relative.`);
  }
  return dirs.filter(Boolean).map((dir) => path.resolve(dir));
}
