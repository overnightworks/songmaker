// A mocked shared album for the share-album-player flows: the real seeded
// album is three songs of three seconds, too short to hold a state still and
// too few to scroll. The mock serves a long, rangeable audio for every song.

import { readFileSync } from 'node:fs';
import { expect, type Locator, type Page } from '@playwright/test';
import { BASE_URL, TAKE_FIXTURE } from './seed';

const AUDIO_FRAME_SYNC = Buffer.from([0xff, 0xf3, 0x40]);
const COPIES_OF_THE_TAKE = 40;
const MOCK_SONG_SECONDS = 120;
const AUDIO_TYPE = 'audio/mpeg';

const MOCK_SLUG = 'mock-album';
export const MOCK_ALBUM_TITLE = 'Mocked Long Album';
export const MOCK_ARTIST = 'Mock Artist';
export const MOCK_UNPLAYABLE_TITLE = 'Hidden Draft';
export const MOCK_URL = `${BASE_URL}/share/${MOCK_SLUG}`;
const MOCK_SONG_FILES = `/shared/${MOCK_SLUG}/audio/`;

interface MockSong {
	title: string;
	lyrics: string | null;
	playable: boolean;
}

export function mockSongTitle(position: number): string {
	return `Mock Song ${position}`;
}

export function mockSongLyrics(position: number): string {
	return `Words of mock song ${position}`;
}

export function mockSongFile(position: number): string {
	return `${MOCK_SONG_FILES}${position}`;
}

export function mockSongFiles(count: number): string[] {
	return Array.from({ length: count }, (_, index) => mockSongFile(index + 1));
}

/** The file of the mock song a row's text names (a title may start with another's, as 1 does 10). */
export function mockSongFileNamedIn(text: string, count: number): string {
	const file = mockSongFiles(count).find((_, index) =>
		new RegExp(`${mockSongTitle(index + 1)}(?!\\d)`).test(text)
	);
	if (!file) throw new Error(`No mock song of ${count} is named in "${text}"`);
	return file;
}

export function mockSongs(count: number): MockSong[] {
	return Array.from({ length: count }, (_, index) => ({
		title: mockSongTitle(index + 1),
		lyrics: mockSongLyrics(index + 1),
		playable: true
	}));
}

// The take's leading Info frame states three seconds; dropping everything
// before its first audio frame lets the repeated frames play for as long as
// they run.
function longAudio(): Buffer {
	const take = readFileSync(TAKE_FIXTURE);
	const firstAudioFrame = take.indexOf(AUDIO_FRAME_SYNC);
	return Buffer.concat(Array(COPIES_OF_THE_TAKE).fill(take.subarray(firstAudioFrame)));
}

function albumPayload(songs: MockSong[], artist: string) {
	return {
		title: MOCK_ALBUM_TITLE,
		artist,
		subtitle: '',
		year: '',
		cover: null,
		songs: songs.map((song, index) => ({
			id: `mock-song-${index + 1}`,
			title: song.title,
			track_number: index + 1,
			audio_url: song.playable ? mockSongFile(index + 1) : null,
			generation_id: `mock-gen-${index + 1}`,
			audio_duration: song.playable ? MOCK_SONG_SECONDS : null,
			lyrics: song.lyrics,
			whisper_cues: null
		}))
	};
}

export async function mockSharedAlbum(
	page: Page,
	songs: MockSong[],
	artist = MOCK_ARTIST
): Promise<void> {
	const audio = longAudio();
	await page.route(`**/shared/${MOCK_SLUG}`, (route) =>
		route.fulfill({ json: albumPayload(songs, artist) })
	);
	await page.route(`**${MOCK_SONG_FILES}*`, (route) => {
		const range = /bytes=(\d+)-(\d*)/.exec(route.request().headers()['range'] ?? '');
		const start = range ? Number(range[1]) : 0;
		const end = range?.[2] ? Number(range[2]) : audio.length - 1;
		return route.fulfill({
			status: range ? 206 : 200,
			contentType: AUDIO_TYPE,
			headers: {
				'accept-ranges': 'bytes',
				...(range && { 'content-range': `bytes ${start}-${end}/${audio.length}` })
			},
			body: audio.subarray(start, end + 1)
		});
	});
}

export function control(page: Page, name: string): Locator {
	return page.locator('.now-playing.page').getByRole('button', { name, exact: true });
}

export async function openMockSharedAlbum(
	page: Page,
	songs = mockSongs(3),
	artist = MOCK_ARTIST
): Promise<void> {
	await mockSharedAlbum(page, songs, artist);
	await page.goto(MOCK_URL);
	await expect(page.getByRole('heading', { level: 1 })).toHaveText(MOCK_ALBUM_TITLE);
}
