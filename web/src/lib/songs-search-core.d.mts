export const SONG_ENUM_OPTIONS: Record<"clear" | "rank" | "option" | "env", readonly string[]>;
export function buildFumensListParams(args: {
  field: string;
  q: string;
  searchMode?: string;
  page: number;
  sortBy?: string;
  sortDir?: "asc" | "desc";
  limit?: number;
}): URLSearchParams;
