import { constants } from "node:fs";
import { open, realpath, stat } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export interface LocalFile {
  name: string;
  /** Lowercase, with the dot. */
  extension: string;
  read(): Promise<Uint8Array<ArrayBuffer>>;
}

const MB = 1024 * 1024;

/** What the API accepts. Anything else is refused here, so a wrong path never leaves the computer. */
const KINDS = {
  model: { label: "a 3D model", extensions: [".glb", ".stl", ".3mf"], maxMb: 50 },
  project: { label: "a .3mf project", extensions: [".3mf"], maxMb: 80 },
  image: { label: "an image", extensions: [".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif", ".gif"], maxMb: 15 },
  video: { label: "a video", extensions: [".mp4", ".mov"], maxMb: 30 },
} as const;

/** Where the rules below look. Paths are real ones, with every link followed. */
export interface Place {
  platform: NodeJS.Platform;
  home: string;
  temp: string;
}

const ALLOW_HINT = " If the user wants to share from there, they can add that folder to PRINTSHARE_ALLOWED_DIRS.";

/**
 * Checks a file without reading it, so that every path can be checked before the first upload.
 *
 * Other people's posts reach the agent through this server, and one of them may ask it to attach
 * a private file. So a path is judged by where it really leads, after every link is followed,
 * and the rule that refuses it is named. `allowedDirs` is PRINTSHARE_ALLOWED_DIRS, or null.
 */
export async function localFile(input: string, wanted: keyof typeof KINDS, allowedDirs: string[] | null = null): Promise<LocalFile> {
  const file = resolvePath(input);
  const cannotOpen = (error: NodeJS.ErrnoException): never => {
    throw new Error(`Could not open ${file}: ${error.message}`);
  };
  const { real, missing } = await followLinks(file).catch(cannotOpen);
  const roots = allowedDirs && (await Promise.all(allowedDirs.map((dir) => realpath(dir).catch(() => null)))).filter((dir) => dir !== null);
  const refused = refusal(file, real, roots && { real: roots, shown: allowedDirs }, await here());
  if (refused) throw new Error(refused);

  const name = path.basename(real);
  const extension = path.extname(name).toLowerCase();
  const { label, extensions, maxMb } = KINDS[wanted === "model" && extension === ".3mf" ? "project" : wanted];
  if (!(extensions as readonly string[]).includes(extension)) {
    throw new Error(`${name} can't be used as ${label}. Supported: ${extensions.join(", ")}.`);
  }
  if (missing) throw new Error(`There is no file at ${file}.`);
  const info = await stat(real).catch(cannotOpen);
  if (!info.isFile()) throw new Error(`${file} is not a regular file, and only regular files are uploaded (rule: regular files only).`);
  if (info.size === 0) throw new Error(`${file} is empty.`);
  if (info.size > maxMb * MB) throw new Error(`${name} is ${Math.ceil(info.size / MB)} MB, but ${label} can be at most ${maxMb} MB.`);

  const changed = new Error(`${name} changed while it was being shared. Try again.`);
  return {
    name,
    extension,
    read: async () => {
      // Opened without following a link, and compared with what was checked, in case it was swapped since.
      const handle = await open(real, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0)).catch(() => {
        throw changed;
      });
      try {
        const now = await handle.stat();
        if (!now.isFile() || now.ino !== info.ino || now.dev !== info.dev || now.size > maxMb * MB) throw changed;
        return new Uint8Array(await handle.readFile());
      } finally {
        await handle.close();
      }
    },
  };
}

/**
 * Why a file is not uploaded, as a sentence that names the rule, or null if it may be.
 * `shown` is the path as it was asked for, `real` the same with every link followed.
 *
 * A folder the user lists in PRINTSHARE_ALLOWED_DIRS is their own choice, so it may itself be
 * hidden or hold application data. What is hidden below it is still refused.
 */
export function refusal(shown: string, real: string, roots: { real: string[]; shown: string[] } | null, { platform, home, temp }: Place): string | null {
  const p = platform === "win32" ? path.win32 : path.posix;
  const inside = (dir: string, target: string): boolean => {
    const rest = p.relative(dir, target);
    return rest !== ".." && !rest.startsWith(`..${p.sep}`) && !p.isAbsolute(rest);
  };

  // A mapped network drive only shows what it is once its links are followed.
  if (isNetworkPath(real)) return networkRefusal(shown);

  const root = roots?.real.filter((dir) => inside(dir, real)).sort((a, b) => b.length - a.length)[0];
  if (roots && root === undefined) {
    return (
      `${shown} was not read: it is outside the folders this server may upload from, checked after following links ` +
      `(rule: PRINTSHARE_ALLOWED_DIRS). Allowed: ${roots.shown.join(", ") || "none"}.`
    );
  }

  const below = root === undefined ? real.slice(p.parse(real).root.length) : p.relative(root, real);
  const hidden = below.split(p.sep).find((segment) => segment.startsWith("."));
  if (hidden !== undefined) {
    return (
      `${shown} was not read: "${hidden}" is hidden, because its name starts with a dot, and hidden files and folders ` +
      `are never uploaded (rule: no hidden files or folders).${ALLOW_HINT}`
    );
  }

  // On Windows the temporary folder, where agents often write what they generate, is inside AppData.
  const exempt = platform === "win32" && inside(temp, real);
  const data = exempt ? undefined : dataFolders(platform, home, p).find((dir) => dir.holds(real, inside));
  if (data !== undefined && !(root !== undefined && data.holds(root, inside))) {
    return (
      `${shown} was not read: it is in ${data.name}, where the system and apps keep their own data, and files from ` +
      `there are never uploaded (rule: no application data).${ALLOW_HINT}`
    );
  }
  return null;
}

interface DataFolder {
  name: string;
  holds(target: string, inside: (dir: string, target: string) => boolean): boolean;
}

/** Where the system and apps keep their own files. Dot folders such as ~/.config are already refused as hidden. */
function dataFolders(platform: NodeJS.Platform, home: string, p: path.PlatformPath): DataFolder[] {
  const folder = (dir: string, except: string[] = []): DataFolder => ({
    name: dir,
    holds: (target, inside) => inside(dir, target) && !except.some((kept) => inside(p.join(dir, kept), target)),
  });
  if (platform === "win32") {
    const segment = (name: string, pattern: RegExp): DataFolder => ({ name, holds: (target) => pattern.test(target) });
    return [segment("AppData", /[\\/]AppData([\\/]|$)/i), segment("ProgramData", /^[a-z]:[\\/]ProgramData([\\/]|$)/i), segment("Windows", /^[a-z]:[\\/]Windows([\\/]|$)/i)];
  }
  if (platform === "darwin") {
    // iCloud Drive, Dropbox, and the like are the user's documents, though macOS keeps them in ~/Library.
    return [folder(p.join(home, "Library"), ["Mobile Documents", "CloudStorage"]), folder("/Library"), folder("/System")];
  }
  return [folder("/etc"), folder("/var/lib"), folder("/proc"), folder("/sys"), folder("/dev")];
}

/** \\server\share and //server/share. Opening one makes Windows sign in to that server. */
const isNetworkPath = (file: string): boolean => /^[\\/]{2}/.test(file);

const networkRefusal = (shown: string): string =>
  `${shown} was not read: it is a network location, and only files on this computer are uploaded (rule: local files only).`;

let place: Promise<Place> | undefined;

/** This computer, looked up once. */
function here(): Promise<Place> {
  const real = (dir: string): Promise<string> => realpath(dir).catch(() => path.resolve(dir));
  place ??= Promise.all([real(homedir()), real(tmpdir())]).then(([home, temp]) => ({ platform: process.platform, home, temp }));
  return place;
}

/**
 * The path with every link followed. A part that does not exist is kept as written, after the
 * part that does, so that a path is judged the same whether or not there is a file at it.
 */
async function followLinks(file: string): Promise<{ real: string; missing: boolean }> {
  const rest: string[] = [];
  for (let current = file; ; ) {
    try {
      return { real: path.join(await realpath(current), ...rest), missing: rest.length > 0 };
    } catch (error) {
      const parent = path.dirname(current);
      const { code } = error as NodeJS.ErrnoException;
      if ((code !== "ENOENT" && code !== "ENOTDIR") || parent === current) throw error;
      rest.unshift(path.basename(current));
      current = parent;
    }
  }
}

/** Refuses a network path here, before anything is looked up: a look alone would already contact that server. */
function resolvePath(input: string): string {
  const value = input.trim();
  let file = value.replace(/^~(?=$|[\\/])/, () => homedir());
  if (value.startsWith("file://")) {
    if (!URL.canParse(value)) throw new Error(`${value} is not a file:// address.`);
    if (!["", "localhost"].includes(new URL(value).hostname)) throw new Error(networkRefusal(value));
    file = fileURLToPath(value);
  }
  if (isNetworkPath(file)) throw new Error(networkRefusal(value));
  return path.resolve(file);
}
