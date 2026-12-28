import type { GenerationItem } from '#lib/api/types.ts';

// What a surface shows of a take.
export interface TakeShown {
	generation: GenerationItem;
	songId: string;
	songTitle: string;
	artist: string;
	albumTitle: string;
	lyrics: string | null;
}

// A take the player can play: what it shows and where its audio is served.
export interface PlaybackInfo extends TakeShown {
	audioUrl: string;
	// Names the take's place in its queue, so two places of one take stay two.
	placeId?: string;
}
