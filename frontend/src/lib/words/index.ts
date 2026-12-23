// Generated from the catalogs by design-catalogs. Do not edit.

import type { Key, Words } from "./en.js";

export const languages = ["en", "de"] as const;
export type Language = (typeof languages)[number];
export const sourceLanguage: Language = "en";
// prettier-ignore
const modules: Record<Language, () => Promise<{ readonly words: Words }>> = {
    "en": () => import("./en.js"),
    "de": () => import("./de.js"),
};
export const loadWords = async (language: Language): Promise<Words> => (await modules[language]()).words;
type MarkedKey = {
    [K in Key]: Words[K] extends readonly unknown[] | ((...values: never[]) => readonly unknown[]) ? K : never;
}[Key];
export type MessageKey = Exclude<Key, MarkedKey>;
type ValuesOf<K extends MessageKey> = Words[K] extends (count: number, gaps: infer G) => string
    ? G & { readonly count: number }
    : Words[K] extends (count: number) => string
      ? { readonly count: number }
      : Words[K] extends (gaps: infer G) => string
        ? G
        : Record<string, never>;
export type Message = { [K in MessageKey]: { readonly key: K; readonly values: ValuesOf<K> } }[MessageKey];
// prettier-ignore
const families: ReadonlySet<string> = new Set(["rail.trackTakes", "rail.trackTakesPick", "railSearch.songCount", "libraryWall.songCount", "albumPage.songTakes", "albumPage.deleteSongs", "albumPage.deleteTakes", "coverMark.waiting", "collectionHeader.songCount", "playlistPage.songCount", "songPage.deleteTakes", "songPage.deleteVersions", "songPage.expiry", "songPage.expiryDays", "versions.takes", "versions.deleteTitleTakes", "versions.deletePick", "referenceExpiry.daysLeft", "takesList.currentHead", "takesList.foldedVersion", "takesList.foldedImported", "takesList.foldedVersionArchived", "takesList.foldedImportedArchived", "takesList.selectedCount", "takesList.bulkDeleteLabel", "takesList.bulkDeleteTitle", "takesList.deleted", "takeRow.expiresIn", "cowriter.messageCount", "share.playlistSubtitle", "workerPool.queueJobs", "takeRetention.days", "takeRetention.confirm", "voicesPage.sampleCount", "voiceDetail.needSamples", "referencesPage.filesFigure", "referencesPage.storageFullFiles", "referenceRow.takes", "referenceRow.versions", "nowPlaying.libraryQueueSkipped", "songHeader.albumLine"]);
export const messageText = (words: Words, message: Message): string | undefined => {
    const { key, values }: { readonly key: string; readonly values: Readonly<Record<string, unknown>> } = message;
    if (!Object.hasOwn(words, key)) return undefined;
    const entry: unknown = (words as Readonly<Record<string, unknown>>)[key];
    if (typeof entry === "string") return entry;
    if (typeof entry !== "function") return undefined;
    const render = entry as (...values: readonly unknown[]) => unknown;
    const { count, ...gaps } = values;
    const sentence = families.has(key) ? render(count, gaps) : render(values);
    return typeof sentence === "string" ? sentence : undefined;
};
