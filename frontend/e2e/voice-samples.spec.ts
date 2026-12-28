// Settings › Voices plays each sample of a voice: the recording uploaded on the page is heard from
// its own player and can be jumped in. The flow uses an account of its own, so the list holds only
// the voice it creates.

import { readFileSync } from 'node:fs';
import { expect, test, type Locator } from './coverage-test';

import { words } from '../src/lib/words/en';
import { FlowGuard } from './helpers';
import { BASE_URL, runMarker, seedAccount, signedInApi, TAKE_FIXTURE } from './seed';

const VOICE_NAME = 'E2E sampled voice';
const SAMPLE_AUDIO_PATH = /^\/api\/loras\/[^/]+\/samples\/[^/]+\/audio$/;
// Inside the three seconds of the take fixture.
const JUMP_TARGET_SECONDS = 2;

test.use({ storageState: { cookies: [], origins: [] } });

function position(player: Locator): Promise<number> {
	return player.evaluate((audio: HTMLAudioElement) => audio.currentTime);
}

test('Settings › Voices plays an uploaded sample and jumps in it', async ({
	context,
	page
}, testInfo) => {
	const guard = new FlowGuard(page);
	const account = await seedAccount(
		`e2e-voice-samples-${testInfo.project.name}-${runMarker()}`
	);
	await context.addCookies(account.cookies);
	const api = await signedInApi(account);
	try {
		const created = await api.post('/api/loras', {
			headers: { origin: BASE_URL },
			data: { name: VOICE_NAME }
		});
		expect(created.ok(), `Create voice failed: ${await created.text()}`).toBeTruthy();

		await page.goto('/settings/voices');
		const voice = page.locator('.lora-card').filter({ hasText: VOICE_NAME });
		await voice.getByRole('button', { name: VOICE_NAME }).click();
		const upload = voice.getByRole('region', { name: words['voiceDetail.addSample'], exact: true });
		await upload.locator('input[type="file"]').setInputFiles({
			name: 'sample.mp3',
			mimeType: 'audio/mpeg',
			buffer: readFileSync(TAKE_FIXTURE)
		});
		await upload.locator('textarea').nth(0).fill('uploaded e2e caption');
		await upload.locator('textarea').nth(1).fill('uploaded e2e lyrics');
		await upload.getByRole('button', { name: words['voiceDetail.addSample'], exact: true }).click();

		const player = voice.locator('.sample-list audio');
		await expect(player).toHaveCount(1);
		const served = page.waitForResponse((response) =>
			SAMPLE_AUDIO_PATH.test(new URL(response.url()).pathname)
		);
		await player.evaluate((audio: HTMLAudioElement) => audio.play());

		// A player asks for a byte range from its first request on.
		expect((await served).status()).toBe(206);
		await expect.poll(() => position(player)).toBeGreaterThan(0);

		await player.evaluate((audio: HTMLAudioElement, target) => {
			audio.pause();
			audio.currentTime = target;
		}, JUMP_TARGET_SECONDS);
		await expect.poll(() => position(player)).toBe(JUMP_TARGET_SECONDS);
		await player.evaluate((audio: HTMLAudioElement) => audio.play());

		await expect.poll(() => position(player)).toBeGreaterThan(JUMP_TARGET_SECONDS);
		guard.assertClean();
	} finally {
		await api.dispose();
	}
});
