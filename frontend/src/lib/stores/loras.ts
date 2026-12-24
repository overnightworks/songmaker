import { writable } from 'svelte/store';
import {
	listLoras,
	getLora,
	createLora as apiCreateLora,
	softDeleteLora as apiSoftDeleteLora,
	trainLora as apiTrainLora
} from '#lib/api/loras.ts';
import type { AvailableModel, UserLoraItem } from '#lib/api/types.ts';

const LORA_ACTIVE_STATUSES = [
	'queued',
	'preprocessing',
	'training',
	'exporting'
] as const satisfies readonly UserLoraItem['status'][];

type LoraActiveStatus = (typeof LORA_ACTIVE_STATUSES)[number];

const LORA_ACTIVE_STATUS_SET: ReadonlySet<string> = new Set(LORA_ACTIVE_STATUSES);

export function isLoraActive(status: string): status is LoraActiveStatus {
	return LORA_ACTIVE_STATUS_SET.has(status);
}

/** A cancelled training the worker has not let go of yet: the voice is still active. */
export function isTrainingStopping(lora: UserLoraItem): boolean {
	return lora.training_cancelled && isLoraActive(lora.status);
}

export const loras = writable<UserLoraItem[]>([]);
export const lorasLoading = writable<boolean>(false);
/** Every model a voice can be trained for, in the server's order. */
export const voiceModels = writable<AvailableModel[]>([]);

let writes = 0;

/** Every change this tab made to a voice goes through here, so an older list cannot undo it. */
function write(change: (list: UserLoraItem[]) => UserLoraItem[]): void {
	writes += 1;
	loras.update(change);
}

export async function loadLoras(includeDeleted: boolean = false): Promise<UserLoraItem[]> {
	lorasLoading.set(true);
	const writesBefore = writes;
	try {
		const { loras: items, models } = await listLoras(includeDeleted);
		if (writes === writesBefore) loras.set(items);
		voiceModels.set(models);
		return items;
	} finally {
		lorasLoading.set(false);
	}
}

export async function refreshLora(loraId: string): Promise<UserLoraItem> {
	const updated = await getLora(loraId);
	write((list) => {
		const idx = list.findIndex((l) => l.id === loraId);
		if (idx === -1) return [...list, updated];
		const copy = list.slice();
		copy[idx] = updated;
		return copy;
	});
	return updated;
}

export async function createLora(name: string): Promise<UserLoraItem> {
	const created = await apiCreateLora(name);
	write((list) => [...list, created]);
	return created;
}

export async function softDeleteLora(loraId: string): Promise<void> {
	await apiSoftDeleteLora(loraId);
	write((list) =>
		list.map((l) => (l.id === loraId ? { ...l, deleted_at: new Date().toISOString() } : l))
	);
}

export async function trainLora(loraId: string, model: string): Promise<UserLoraItem> {
	const updated = await apiTrainLora(loraId, model);
	write((list) => list.map((l) => (l.id === loraId ? updated : l)));
	return updated;
}
