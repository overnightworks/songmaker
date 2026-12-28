// What the player's media elements do during a playback flow, and the jump
// past the loaded part of a take that two flows drive.

import { expect, type Locator, type Page } from './coverage-test';
import type { SeededTrack } from './seed';

const MEDIA_EVENT_BINDING = 'reportMediaEvent';
const PLAYED_ELEMENTS_KEY = 'e2ePlayedMediaElements';
const STOPPING_EVENTS = ['pause', 'ended'];
const SEEKING_EVENT = 'seeking';
const WAITING_EVENT = 'waiting';
// A new source on an element that already held one empties it first.
const SOURCE_SWAP_EVENT = 'emptied';
const WATCHED_EVENTS = [...STOPPING_EVENTS, SEEKING_EVENT, WAITING_EVENT, SOURCE_SWAP_EVENT];
const RECOVERY_QUERY = 'recover';
const NETWORK_PIECE_BYTES = 64 * 1024;
// Enough of the take left to play on after a jump near its end.
const SECONDS_LEFT_AFTER_THE_JUMP = 10;
/** The rest of the take after such a jump plus the next one's start, with room for a slow runner. */
export const CROSSING_TIMEOUT_MS = (SECONDS_LEFT_AFTER_THE_JUMP + 15) * 1000;
// Past the place a jump asked for by this much, the element plays there.
const PLAYING_PAST_THE_PLACE_SECONDS = 0.5;
// The whole take has to be appended first, with room for a slow runner.
const ARRIVAL_TIMEOUT_MS = 30_000;

/**
 * When each take's audio was first requested and how often, which elements
 * played from which kind of source, where they seeked to or ran out of audio,
 * and which stopped or swapped their source. The player's decks are detached `Audio` elements,
 * out of reach of any DOM query, so every element that plays reports its own
 * events through a binding and is kept on the window for its clock.
 */
export class PlaybackTimeline {
	private readonly requested = new Map<string, number>();
	private readonly requestCounts = new Map<string, number>();
	private readonly playingElements = new Set<number>();
	readonly stops: string[] = [];
	readonly seeks: number[] = [];
	readonly waits: number[] = [];
	readonly sourcesPlayed: string[] = [];
	readonly recoveryRequests: string[] = [];
	readonly backwardSeeks: number[] = [];
	position = 0;
	sourceSwaps = 0;

	static async watch(page: Page): Promise<PlaybackTimeline> {
		const timeline = new PlaybackTimeline();
		page.on('request', (sent) => timeline.recordRequest(sent.url()));
		await page.exposeFunction(
			MEDIA_EVENT_BINDING,
			(element: number, event: string, source: string, position: number) => {
				if (event === 'seek-back') timeline.backwardSeeks.push(position);
				else if (event === 'timeupdate') timeline.position = position;
				else timeline.recordMediaEvent(element, event, source, position);
			}
		);
		await page.addInitScript(
			({ binding, elementsKey, watchedEvents }) => {
				const elementIds = new WeakMap<HTMLMediaElement, number>();
				const played: HTMLMediaElement[] = [];
				Reflect.set(window, elementsKey, played);
				const position = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
				if (!position?.set) throw new Error('HTMLMediaElement has no currentTime setter');
				const setPosition = position.set;
				Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
					...position,
					set(this: HTMLMediaElement, to: number) {
						const from = this.currentTime;
						if (to < from)
							Reflect.get(window, binding).call(
								window,
								elementIds.get(this),
								'seek-back',
								this.src,
								from - to
							);
						setPosition.call(this, to);
					}
				});
				const nativePlay = HTMLMediaElement.prototype.play;
				HTMLMediaElement.prototype.play = function () {
					if (!elementIds.has(this)) {
						const id = played.push(this) - 1;
						elementIds.set(this, id);
						const report = (event: string) =>
							Reflect.get(window, binding).call(window, id, event, this.src, this.currentTime);
						report('play');
						this.addEventListener('timeupdate', () => report('timeupdate'));
						for (const event of watchedEvents) this.addEventListener(event, () => report(event));
					}
					return nativePlay.call(this);
				};
			},
			{
				binding: MEDIA_EVENT_BINDING,
				elementsKey: PLAYED_ELEMENTS_KEY,
				watchedEvents: WATCHED_EVENTS
			}
		);
		return timeline;
	}

	requestedAt(track: SeededTrack): number | undefined {
		return this.requested.get(track.audioPath);
	}

	requestsOf(track: SeededTrack): number {
		return this.requestCounts.get(track.audioPath) ?? 0;
	}

	// The clock of the one element the deck plays on, 0 until it first plays.
	static clockOf(page: Page): Promise<number> {
		return page.evaluate(
			(elementsKey) =>
				(Reflect.get(window, elementsKey) as HTMLMediaElement[])[0]?.currentTime ?? 0,
			PLAYED_ELEMENTS_KEY
		);
	}

	// How far that element's audio is loaded, on the same clock.
	static loadedUntilOf(page: Page): Promise<number> {
		return page.evaluate((elementsKey) => {
			const { buffered } = (Reflect.get(window, elementsKey) as HTMLMediaElement[])[0];
			return buffered.end(buffered.length - 1);
		}, PLAYED_ELEMENTS_KEY);
	}

	get elementsPlayed(): number {
		return this.playingElements.size;
	}

	private recordRequest(url: string): void {
		const parsed = new URL(url);
		const path = decodeURIComponent(parsed.pathname);
		if (!this.requested.has(path)) this.requested.set(path, performance.now());
		this.requestCounts.set(path, (this.requestCounts.get(path) ?? 0) + 1);
		if (parsed.searchParams.has(RECOVERY_QUERY)) this.recoveryRequests.push(url);
	}

	private recordMediaEvent(element: number, event: string, source: string, position: number): void {
		if (!this.playingElements.has(element)) this.sourcesPlayed.push(new URL(source).protocol);
		this.playingElements.add(element);
		if (STOPPING_EVENTS.includes(event)) this.stops.push(`${event} on element ${element}`);
		if (event === SEEKING_EVENT) this.seeks.push(position);
		if (event === WAITING_EVENT) this.waits.push(position);
		if (event === SOURCE_SWAP_EVENT) this.sourceSwaps += 1;
	}
}

/**
 * Hands every audio answer to the page in the small pieces a network delivers.
 * A mocked or local answer can arrive whole, and the continuous deck appends a
 * piece whole, however far past the minute it keeps ahead of the playhead.
 */
export async function deliverAudioInPieces(page: Page): Promise<void> {
	await page.addInitScript((pieceBytes) => {
		const answer = window.fetch;
		window.fetch = async (input, init) => {
			const response = await answer(input, init);
			if (!response.body || response.headers.get('content-type') !== 'audio/mpeg') return response;
			const inPieces = new TransformStream<Uint8Array, Uint8Array>({
				transform(whole, pieces) {
					for (let at = 0; at < whole.length; at += pieceBytes)
						pieces.enqueue(whole.subarray(at, at + pieceBytes));
				}
			});
			return new Response(response.body.pipeThrough(inPieces), response);
		};
	}, NETWORK_PIECE_BYTES);
}

/**
 * Once the first take sounds, jumps on its seek line to ten seconds before its
 * end, past what is loaded, and returns once the element plays there. Waits of
 * the element are counted afresh from that moment on.
 */
export async function jumpNearTheEnd(
	page: Page,
	timeline: PlaybackTimeline,
	seekLine: Locator
): Promise<void> {
	await expect.poll(() => timeline.position).toBeGreaterThan(0);
	const place = Number(await seekLine.getAttribute('max')) - SECONDS_LEFT_AFTER_THE_JUMP;
	expect(await PlaybackTimeline.loadedUntilOf(page)).toBeLessThan(place);
	await seekLine.fill(place.toFixed(1));
	await expect
		.poll(() => timeline.position, { timeout: ARRIVAL_TIMEOUT_MS })
		.toBeGreaterThan(place + PLAYING_PAST_THE_PLACE_SECONDS);
	timeline.waits.length = 0;
}
