// The one place the app's address of a take's audio is spelled: a take the
// player holds carries it, so a standby deck and the deck's append agree on it.
const TAKE_AUDIO_PREFIX = '/audio/';

export function takeAudioUrl(mp3Path: string): string {
	return TAKE_AUDIO_PREFIX + mp3Path;
}
