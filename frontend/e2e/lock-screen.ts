import type { Page } from './coverage-test';

interface LockScreenMoment {
	title: string | null;
	state: MediaSessionPlaybackState;
}

interface LockScreenPosition {
	duration: number;
	position: number;
}

interface LockScreenWindow {
	lockScreen: {
		moments: LockScreenMoment[];
		position: LockScreenPosition | null;
		press: (action: MediaSessionAction, seekTime?: number) => void;
	};
}

// A locked phone shows only the page's media session: the page writes down
// every title and state it hands the session, the position it last published,
// and keeps the actions it installs there so the flow can press them as the
// lock screen would. Neither the actions nor the position can be read back
// from the browser, so the session's setters are wrapped before the page runs.
export async function watchTheLockScreen(page: Page): Promise<void> {
	await noteTitlesAndStates(page);
	await keepActionsAndPosition(page);
}

async function noteTitlesAndStates(page: Page): Promise<void> {
	await page.addInitScript(() => {
		const session = navigator.mediaSession;
		const prototype = Object.getPrototypeOf(session) as MediaSession;
		const metadata = Object.getOwnPropertyDescriptor(prototype, 'metadata');
		const state = Object.getOwnPropertyDescriptor(prototype, 'playbackState');
		if (!metadata?.get || !metadata.set || !state?.get || !state.set)
			throw new Error('The media session has no metadata or playbackState accessors');
		const readMetadata = metadata.get;
		const writeMetadata = metadata.set;
		const readState = state.get;
		const writeState = state.set;
		const moments: LockScreenMoment[] = [];
		const noteTheMoment = () =>
			moments.push({
				title: (readMetadata.call(session) as MediaMetadata | null)?.title ?? null,
				state: readState.call(session) as MediaSessionPlaybackState
			});
		Object.defineProperty(session, 'metadata', {
			configurable: true,
			get: () => readMetadata.call(session),
			set: (value: MediaMetadata | null) => {
				writeMetadata.call(session, value);
				noteTheMoment();
			}
		});
		Object.defineProperty(session, 'playbackState', {
			configurable: true,
			get: () => readState.call(session),
			set: (value: MediaSessionPlaybackState) => {
				writeState.call(session, value);
				noteTheMoment();
			}
		});
		(window as unknown as Partial<LockScreenWindow>).lockScreen = {
			moments,
			position: null,
			press: () => {
				throw new Error('The page installed no lock-screen actions');
			}
		};
	});
}

async function keepActionsAndPosition(page: Page): Promise<void> {
	await page.addInitScript(() => {
		const session = navigator.mediaSession;
		const lockScreen = (window as unknown as LockScreenWindow).lockScreen;
		const actions = new Map<MediaSessionAction, MediaSessionActionHandler | null>();
		const setActionHandler = session.setActionHandler.bind(session);
		session.setActionHandler = (action, handler) => {
			actions.set(action, handler);
			setActionHandler(action, handler);
		};
		const setPositionState = session.setPositionState.bind(session);
		session.setPositionState = (published) => {
			lockScreen.position = published?.duration
				? { duration: published.duration, position: published.position ?? 0 }
				: null;
			setPositionState(published);
		};
		lockScreen.press = (action, seekTime) => {
			const handler = actions.get(action);
			if (!handler) throw new Error(`The page installed no lock-screen ${action}`);
			handler({ action, seekTime });
		};
	});
}

export function lockScreenMoments(page: Page): Promise<LockScreenMoment[]> {
	return page.evaluate(() => (window as unknown as LockScreenWindow).lockScreen.moments);
}

export async function lockScreenNow(page: Page): Promise<LockScreenMoment | undefined> {
	return (await lockScreenMoments(page)).at(-1);
}

// The position the page last published; null once it cleared it or none was.
export function lockScreenPosition(page: Page): Promise<LockScreenPosition | null> {
	return page.evaluate(() => (window as unknown as LockScreenWindow).lockScreen.position);
}

export function pressOnTheLockScreen(
	page: Page,
	action: MediaSessionAction,
	seekTime?: number
): Promise<void> {
	return page.evaluate(
		([pressed, seekTo]) => {
			(window as unknown as LockScreenWindow).lockScreen.press(pressed, seekTo);
		},
		[action, seekTime] as const
	);
}
