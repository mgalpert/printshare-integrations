import type { Config } from "./config.ts";
import type { LocalFile } from "./files.ts";

// The parts of docs/API_CONTRACT.md this server reads.

export interface MediaItem {
  id: string;
  url: string;
  mimeType: string;
  kind: "photo" | "plate_preview" | "video" | "model_3d";
  posterUrl: string | null;
  triangles: number | null;
}

export interface PrintMetadata {
  sourceUrl: string | null;
  designerName: string | null;
  printerName: string | null;
  filament: string | null;
  filaments?: Array<{
    material: string;
    colorName: string | null;
    colorHex: string | null;
    finish: string | null;
    weightGrams: number | null;
  }>;
  weightGrams: number | null;
  durationSeconds: number | null;
  modelTitle: string | null;
  prompt: string | null;
  generator: string | null;
  aiAssisted?: boolean;
}

export interface Post {
  id: string;
  type: "printed" | "made" | "found";
  title: string;
  caption: string;
  author: { handle: string; displayName: string; mutedByMe: boolean };
  media: MediaItem[];
  metadata: PrintMetadata;
  likeCount: number;
  commentCount: number;
  recentComments: {
    author: { handle: string; mutedByMe: boolean };
    body: string;
    media: MediaItem[];
    createdAt: string;
  }[];
  createdAt: string;
}

export interface Inspection {
  previewMedia: MediaItem | null;
  modelMedia: MediaItem | null;
  suggestedTitle: string | null;
  metadata: PrintMetadata;
}

export interface CatalogFilament {
  id: string;
  brand: string;
  material: string;
  finish: string;
  colorName: string;
  colorHex: string;
  secondaryColorHex?: string | null;
  diameterMm: number;
  weightGrams: number;
  spoolWeightGrams?: number | null;
  sku?: string | null;
}

export interface UserFilament {
  id: string;
  catalogId: string | null;
  brand: string;
  material: string;
  finish: string | null;
  colorName: string;
  colorHex: string;
  secondaryColorHex: string | null;
  diameterMm: number;
  totalGrams: number;
  remainingGrams: number;
  spoolWeightGrams: number | null;
  status: "in_stock" | "low" | "empty" | "archived";
  printerSlot: string | null;
  barcode: string | null;
  sku: string | null;
  nfcUid: string | null;
  notes: string;
  createdAt: string;
  updatedAt: string;
}

export interface SyncAmsResult {
  filaments: UserFilament[];
  createdCount: number;
  updatedCount: number;
  unloadedCount: number;
}

const REQUEST_TIMEOUT_MS = 60_000;
const UPLOAD_TIMEOUT_MS = 5 * 60_000;
const TOKEN_HELP = "Copy the personal token (ing_...) from PrintShare → Profile → Printer & Slicer Setup into PRINTSHARE_TOKEN, then restart this MCP server.";

class TokenError extends Error {}

/** Talks to the PrintShare API. Every failure is an Error whose message an agent can act on. */
export class PrintShareClient {
  readonly #config: Config;

  constructor(config: Config) {
    this.#config = config;
  }

  async whoami(): Promise<{ handle: string; displayName: string }> {
    return (await this.#request<{ user: { handle: string; displayName: string } }>("GET", "/v1/ingest/verify")).user;
  }

  async filamentShelf(): Promise<unknown> {
    try {
      return await this.#request("GET", "/v1/filaments");
    } catch (error) {
      // Only local setup guidance is safe. A server error or redirect can echo private shelf data or credentials.
      if (error instanceof TokenError) throw error;
      throw new Error("Could not read the PrintShare Filament Shelf. Check PRINTSHARE_URL and try again.");
    }
  }

  async upload(file: LocalFile): Promise<MediaItem> {
    return (await this.#send<{ media: MediaItem }>("/v1/media", file)).media;
  }

  inspect3mf(file: LocalFile): Promise<Inspection> {
    return this.#send("/v1/media/inspect-3mf", file);
  }

  async createPost(body: unknown): Promise<Post> {
    return (await this.#request<{ post: Post }>("POST", "/v1/posts", JSON.stringify(body))).post;
  }

  listPosts(query: Record<string, string | number | boolean | undefined>): Promise<{ posts: Post[]; nextCursor: string | null }> {
    const given = Object.entries(query).flatMap(([key, value]): [string, string][] => (value === undefined ? [] : [[key, String(value)]]));
    return this.#request("GET", `/v1/posts?${new URLSearchParams(given)}`);
  }

  async getPost(postId: string): Promise<Post> {
    return (await this.#request<{ post: Post }>("GET", `/v1/posts/${encodeURIComponent(postId)}`)).post;
  }

  createComment(postId: string, body: unknown): Promise<{ comment: { id: string; body: string; media: MediaItem[] }; commentCount: number }> {
    return this.#request("POST", `/v1/posts/${encodeURIComponent(postId)}/comments`, JSON.stringify(body));
  }

  searchFilamentCatalog(query: Record<string, string | number | undefined>): Promise<{ filaments: CatalogFilament[]; total: number }> {
    const given = Object.entries(query).flatMap(([key, value]): [string, string][] => (value === undefined ? [] : [[key, String(value)]]));
    return this.#request("GET", `/v1/filaments/catalog?${new URLSearchParams(given)}`);
  }

  async listFilaments(query: Record<string, string | boolean | undefined> = {}): Promise<UserFilament[]> {
    const given = Object.entries(query).flatMap(([key, value]): [string, string][] => (value === undefined ? [] : [[key, String(value)]]));
    const qs = given.length ? `?${new URLSearchParams(given)}` : "";
    return (await this.#request<{ filaments: UserFilament[] }>("GET", `/v1/filaments${qs}`)).filaments;
  }

  async createFilament(body: unknown): Promise<UserFilament> {
    return (await this.#request<{ filament: UserFilament }>("POST", "/v1/filaments", JSON.stringify(body))).filament;
  }

  importFilaments(body: unknown): Promise<{ filaments: UserFilament[]; importedCount: number; skippedCount: number }> {
    return this.#request("POST", "/v1/filaments/import", JSON.stringify(body));
  }

  async updateFilament(id: string, body: unknown): Promise<UserFilament> {
    return (await this.#request<{ filament: UserFilament }>("PATCH", `/v1/filaments/${encodeURIComponent(id)}`, JSON.stringify(body))).filament;
  }

  async useFilament(id: string, body: unknown): Promise<UserFilament> {
    return (await this.#request<{ filament: UserFilament }>("POST", `/v1/filaments/${encodeURIComponent(id)}/use`, JSON.stringify(body))).filament;
  }

  syncAms(body: unknown): Promise<SyncAmsResult> {
    return this.#request("POST", "/v1/filaments/sync-ams", JSON.stringify(body));
  }

  async #send<T>(path: string, file: LocalFile): Promise<T> {
    const form = new FormData();
    form.set("file", new File([await file.read()], file.name));
    try {
      return await this.#request<T>("POST", path, form);
    } catch (error) {
      throw new Error(`Could not upload ${file.name}: ${(error as Error).message}`);
    }
  }

  async #request<T>(method: string, path: string, body?: string | FormData): Promise<T> {
    const { serverUrl, token } = this.#config;
    if (!token) throw new TokenError(`PrintShare is not connected yet. ${TOKEN_HELP}`);

    let response: Response;
    let text: string;
    try {
      response = await fetch(serverUrl + path, {
        method,
        headers: { "X-Ingest-Token": token, ...(typeof body === "string" && { "Content-Type": "application/json" }) },
        body,
        // Following a redirect could hand the token to another site.
        redirect: "manual",
        signal: AbortSignal.timeout(body instanceof FormData ? UPLOAD_TIMEOUT_MS : REQUEST_TIMEOUT_MS),
      });
      text = await response.text();
    } catch (error) {
      const { name, message, cause } = error as Error;
      if (name !== "TimeoutError") {
        throw new Error(`Could not reach PrintShare at ${serverUrl}: ${cause instanceof Error ? cause.message || cause.name : message}`);
      }
      const repeat = method === "GET" ? "" : " It may still have gone through, so check with printshare_list_posts before trying again.";
      throw new Error(`PrintShare at ${serverUrl} took too long to answer.${repeat}`);
    }

    if (response.status >= 300 && response.status < 400) {
      throw new Error(`${serverUrl} redirects to ${response.headers.get("location")}. Set PRINTSHARE_URL to the API's own address.`);
    }
    const data = parseJson(text);
    if (response.status === 401) throw new TokenError(`PrintShare did not accept the token. ${TOKEN_HELP}`);
    if (!response.ok) throw new Error(data?.error?.message ?? `PrintShare at ${serverUrl} answered with an error (HTTP ${response.status}).`);
    if (!data) throw new Error(`${serverUrl} did not answer like a PrintShare API. Check PRINTSHARE_URL.`);
    return data as T;
  }
}

function parseJson(text: string): { error?: { message?: string } } | null {
  try {
    const value: unknown = JSON.parse(text);
    return typeof value === "object" ? value : null;
  } catch {
    return null;
  }
}
