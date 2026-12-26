import { z } from "zod";

const requirement = z.strictObject({
  material: z.string().trim().max(40).nullish().describe("One material code, e.g. PLA, PLA+ or PETG-CF. Omit if ambiguous."),
  weightGrams: z.number().min(0).max(1_000_000).nullish().describe("Grams needed for this material. Omit if unknown. Zero is treated as unknown."),
});

export const filamentCheckTool = {
  title: "Check filament for a print",
  description:
    "Checks the connected user's Filament Shelf without changing it. Compares remaining grams by exact material, combining repeated requirements. " +
    "Reports single-spool coverage, multiple spools, shortages and unknowns. Check color, diameter and printer compatibility separately.",
  inputSchema: {
    requirements: z.array(requirement).min(1).max(16).describe("One entry per filament. Never guess a split from a multi-material total."),
  },
  annotations: { readOnlyHint: true, openWorldHint: true },
};

const spool = z.object({
  id: z.string().min(1),
  material: z.string().trim().min(1),
  finish: z.string().nullish(),
  colorHex: z.string().regex(/^#[0-9A-F]{6}$/i),
  remainingGrams: z.number().min(0).max(Number.MAX_SAFE_INTEGER).nullable(),
  status: z.enum(["in_stock", "low", "empty", "archived"]),
});
const shelf = z.object({ filaments: z.array(spool) });

// Require one recognizable code. Never extract a base polymer from a label like "PLA / PETG".
const materialCode = /^(?:PLA|PETG|PET|PCTG|ABS|ASA|TPU|TPE|PA\d*|PC|PVA|HIPS|RESIN|PPS|PVB|PEI|PP|WOOD|PEEK|BIOFUSION|FLAX|GREENTEC|PEARL|PEBA|PPA|NYLON|BVOH)(?:\+|-(?:CF\d*|GF\d*|HF|HS|ESD|FR|\d+A))?$/;

function spoolMaterial({ material, finish }: z.infer<typeof spool>): string {
  const code = material.toUpperCase();
  // The catalog also stores composites as e.g. material PETG and finish CF.
  const additive = finish?.trim().toUpperCase();
  if ((additive === "CF" || additive === "GF") && !/-[CG]F\d*$/.test(code)) return `${code}-${additive}`;
  return code;
}

type Status = "enough" | "multiple_spools" | "short" | "unknown";
type Demand = { knownRequiredGrams: number; unknownWeight: boolean };

// Remove floating point noise when combining decimal weights from the slicer and shelf.
const grams = (value: number) => Number(value.toPrecision(15));

function overallStatus(statuses: Status[], hasUnknownRequirements: boolean): Status {
  if (statuses.includes("short")) return "short";
  if (hasUnknownRequirements || statuses.includes("unknown")) return "unknown";
  return statuses.includes("multiple_spools") ? "multiple_spools" : "enough";
}

export function checkFilament(response: unknown, requirements: z.infer<typeof requirement>[]) {
  const parsed = shelf.safeParse(response);
  if (!parsed.success || new Set(parsed.data.filaments.map((s) => s.id)).size !== parsed.data.filaments.length) {
    throw new Error("PrintShare returned an invalid Filament Shelf. Check your shelf and try again.");
  }
  const active = parsed.data.filaments.filter(
    (s) => (s.status === "in_stock" || s.status === "low") && s.remainingGrams !== 0,
  );
  const stock = Map.groupBy(active, spoolMaterial);

  const demands = new Map<string, Demand>();
  const unknownRequirements = [];
  for (const [index, entry] of requirements.entries()) {
    const code = entry.material?.toUpperCase();
    const material = code && materialCode.test(code) ? code : null;
    const weightGrams = entry.weightGrams || null;
    if (!material || !weightGrams) unknownRequirements.push({ requirement: index + 1, material, weightGrams });
    if (!material) continue;
    const demand = demands.get(material) ?? { knownRequiredGrams: 0, unknownWeight: false };
    if (weightGrams) demand.knownRequiredGrams += weightGrams;
    else demand.unknownWeight = true;
    demands.set(material, demand);
  }

  const lines: string[] = [];
  const materials = Array.from(demands, ([material, demand]) => {
    const spools = (stock.get(material) ?? []).map(({ colorHex, remainingGrams, status }) => ({ colorHex, remainingGrams, status }));
    const needed = grams(demand.knownRequiredGrams);
    const available = grams(spools.reduce((sum, s) => sum + (s.remainingGrams ?? 0), 0));
    const unknownStock = spools.some((s) => s.remainingGrams === null);
    const required = needed ? `${demand.unknownWeight ? "at least " : ""}${needed} g needed` : "weight needed unknown";
    const stockNote = unknownStock ? " Some spools have no recorded weight." : "";
    const summary = `${material} — ${required}, ${available} g recorded on hand.${stockNote}`;
    const shortfall = grams(Math.max(0, needed - available));
    let status: Status;
    if (available < needed && !unknownStock) {
      status = "short";
      lines.push(`${summary} ${demand.unknownWeight ? "At least " : ""}${shortfall} g short.`);
    } else if (demand.unknownWeight || available < needed) {
      status = "unknown";
      lines.push(`${summary} Coverage is unknown.`);
    } else if (spools.some((s) => s.remainingGrams !== null && grams(s.remainingGrams) >= needed)) {
      status = "enough";
      lines.push(`${summary} One spool is enough.`);
    } else {
      status = "multiple_spools";
      lines.push(`${summary} Enough across multiple spools. Check that a spool change is possible.`);
    }
    return {
      material,
      status,
      knownRequiredGrams: needed,
      knownAvailableGrams: available,
      shortfallGrams: status === "unknown" ? null : shortfall,
      spools,
    };
  });
  for (const { requirement, material, weightGrams } of unknownRequirements) {
    const missing = [!material && "material", !weightGrams && "weight"].filter(Boolean).join(" and ");
    lines.push(`Requirement ${requirement} has unknown ${missing}.`);
  }
  const status = overallStatus(materials.map((m) => m.status), unknownRequirements.length > 0);
  return { summary: lines.join("\n"), result: { status, materials, unknownRequirements } };
}
