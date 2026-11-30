import type { ClientType } from "../types";

export const SOURCE_DISCLOSURE_STORAGE_KEY: string;
export const SOURCE_ORDER: ClientType[];
export function parseExpandedSources(raw: string | null | undefined): ClientType[];
export function serializeExpandedSources(list: readonly ClientType[]): string;
export function toggleExpandedSource(list: readonly ClientType[], client: ClientType): ClientType[];
type StorageLike = Pick<Storage, "getItem" | "setItem"> | null;
export function loadExpandedSources(storage?: StorageLike): ClientType[];
export function saveExpandedSources(list: readonly ClientType[], storage?: StorageLike): void;
