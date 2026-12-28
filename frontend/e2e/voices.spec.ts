import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { expect, test, type APIRequestContext, type Locator, type Page } from './coverage-test';
import { words } from '../src/lib/words/en';
import type { Message } from '../src/lib/words/index';
import { RESOURCE_EVENT_STREAM_PATH } from '../src/lib/constants/resource-sync';

import {
	deleteVoiceProofData,
	queueGenerateForVoiceProof,
	queueVoiceAdapterComparison,
	seedVoiceAdapterComparisonSong,
	seedVoiceDrafts,
	seedVoiceTake,
	VOICES_OCCUPANCY_PROMPT,
	type QueuedJob
} from './seed';

const FAILED_TRAINING_CAPTION = 'e2e fake training failure';
const HELD_TRAINING_CAPTION = 'e2e held training';
const TAKE_FIXTURE = fileURLToPath(new URL('./fixtures/take.mp3', import.meta.url));

// Only the stack with the Voices worker override can train and load a voice.
test.skip(
	process.env.E2E_VOICES_STACK !== '1',
	'Voices proof requires the docker/docker-compose.e2e-voices.yml worker override.'
);

interface VoiceState {
	id: string;
	status: string;
	model_mode: string;
	training_model: string | null;
	storage_path: string | null;
	training_job_id: string | null;
	error: string | null;
	error_message: Message | null;
}

interface CreatedVoice {
	card: Locator;
	id: string;
}

interface GeneratedTake {
	id: string;
	wav_path: string | null;
}

interface GeneratedSong {
	generations: GeneratedTake[];
}

async function createVoice(page: Page, name: string): Promise<CreatedVoice> {
	await page.getByRole('button', { name: words['voicesPage.newVoice'], exact: true }).click();
	await page.getByPlaceholder(words['voicesPage.namePlaceholder']).fill(name);
	const createdResponse = page.waitForResponse(
		(response) =>
			response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/loras'
	);
	await page.getByRole('button', { name: words['voicesPage.create'], exact: true }).click();
	const response = await createdResponse;
	expect(response.ok(), `Create voice failed: ${await response.text()}`).toBeTruthy();
	const { id } = (await response.json()) as { id: string };
	const card = page.locator('.lora-card').filter({ hasText: name });
	await expect(card).toBeVisible();
	return { card, id };
}

async function addOwnTake(voice: Locator, sourceTitle: string): Promise<void> {
	const ownTakesResponse = voice
		.page()
		.waitForResponse(
			(response) =>
				response.request().method() === 'GET' &&
				new URL(response.url()).pathname === '/api/own-playable-takes'
		);
	await voice.getByRole('button', { name: words['voiceDetail.ownTakesOpen'], exact: true }).click();
	await expect((await ownTakesResponse).ok()).toBeTruthy();
	const ownTakes = voice.getByRole('region', { name: words['voiceDetail.ownTakes'], exact: true });
	const sourceTake = ownTakes.locator('li').filter({ hasText: sourceTitle });
	await expect(sourceTake).toContainText('Take 1');
	await sourceTake.getByRole('button', { name: words['voiceDetail.useTake'], exact: true }).click();
	await expect(voice.locator('.sample-list li')).toHaveCount(1);
}

async function addUploadedSample(
	voice: Locator,
	caption: string,
	lyrics: string,
	expectedSampleCount: number
): Promise<void> {
	const upload = voice.getByRole('region', { name: words['voiceDetail.addSample'], exact: true });
	const fileInput = upload.locator('input[type="file"]');
	await fileInput.setInputFiles({
		name: `${caption.replaceAll(' ', '-')}.mp3`,
		mimeType: 'audio/mpeg',
		buffer: readFileSync(TAKE_FIXTURE)
	});
	await upload.locator('textarea').nth(0).fill(caption);
	await upload.locator('textarea').nth(1).fill(lyrics);
	await upload.getByRole('button', { name: words['voiceDetail.addSample'], exact: true }).click();
	await expect(voice.locator('.sample-list li')).toHaveCount(expectedSampleCount);
}

/** The last sample's caption tells the test worker how the training ends. */
async function addThreeSamples(
	voice: Locator,
	sourceTitle: string,
	lastCaption: string = 'second uploaded e2e caption'
): Promise<void> {
	await addOwnTake(voice, sourceTitle);
	await addUploadedSample(voice, 'uploaded e2e caption', 'uploaded e2e lyrics', 2);
	await addUploadedSample(voice, lastCaption, 'second uploaded e2e lyrics', 3);
}

async function readVoice(request: APIRequestContext, voiceId: string): Promise<VoiceState> {
	const response = await request.get(`/api/loras/${voiceId}`);
	expect(response.ok(), `GET voice failed: ${await response.text()}`).toBeTruthy();
	return (await response.json()) as VoiceState;
}

async function readJob(request: APIRequestContext, jobId: string): Promise<QueuedJob> {
	const response = await request.get(`/api/jobs/${jobId}`);
	expect(response.ok(), `GET job failed: ${await response.text()}`).toBeTruthy();
	return (await response.json()) as QueuedJob;
}

async function readGeneratedSong(
	request: APIRequestContext,
	songId: string
): Promise<GeneratedSong> {
	const response = await request.get(`/api/songs/${songId}`);
	expect(response.ok(), `GET song failed: ${await response.text()}`).toBeTruthy();
	return (await response.json()) as GeneratedSong;
}

async function waitForGeneratedTake(
	request: APIRequestContext,
	songId: string,
	jobId: string
): Promise<GeneratedTake> {
	await expect
		.poll(() => readJob(request, jobId).then((job) => job.status), { timeout: 40_000 })
		.toBe('completed');
	await expect
		.poll(() => readGeneratedSong(request, songId).then((song) => song.generations.at(0) ?? null))
		.not.toBeNull();
	const take = (await readGeneratedSong(request, songId)).generations.at(0);
	if (!take) throw new Error(`Generation job ${jobId} completed without a take`);
	return take;
}

async function readGeneratedWav(request: APIRequestContext, take: GeneratedTake): Promise<Buffer> {
	expect(take.wav_path).toBeTruthy();
	const response = await request.get(`/audio/${take.wav_path}`);
	expect(response.ok(), `GET generated WAV failed: ${await response.text()}`).toBeTruthy();
	return response.body();
}

function trainingJobId(voice: VoiceState): string {
	expect(voice.training_job_id).toBeTruthy();
	if (!voice.training_job_id) throw new Error(`Voice ${voice.id} has no training job`);
	return voice.training_job_id;
}

async function waitForReadyVoice(request: APIRequestContext, voiceId: string): Promise<void> {
	await expect
		.poll(() => readVoice(request, voiceId).then((voice) => voice.status), { timeout: 40_000 })
		.toBe('ready');
}

function modelSelect(voice: Locator): Locator {
	return voice.getByRole('combobox', { name: words['recipe.model'], exact: true });
}

async function trainVoice(voice: Locator, model: string): Promise<void> {
	await modelSelect(voice).selectOption(model);
	await voice.getByRole('button', { name: words['voiceDetail.trainVoice'], exact: true }).click();
}

/** Asks to train a finished voice again and returns the question the card puts first. */
async function askToTrainAgain(voice: Locator, model: string): Promise<Locator> {
	await modelSelect(voice).selectOption(model);
	await voice.getByRole('button', { name: words['voiceDetail.trainAgain'], exact: true }).click();
	const question = voice.page().getByRole('dialog', { name: words['voiceDetail.retrainTitle'] });
	await expect(question).toBeVisible();
	return question;
}

async function answerRetrain(question: Locator, answer: string): Promise<void> {
	await question.getByRole('button', { name: answer, exact: true }).click();
	await expect(question).toBeHidden();
}

// A viewport capture: capturing a tall element resizes the desktop viewport, which remounts the page.
async function keepScreenshot(name: string, focus: Locator): Promise<void> {
	await focus.evaluate((element) => element.scrollIntoView({ block: 'center' }));
	await focus.page().screenshot({ path: test.info().outputPath(`${name}.png`) });
}

async function readVoiceModels(
	api: APIRequestContext
): Promise<{ id: string; is_active: boolean }[]> {
	const response = await api.get('/api/loras');
	expect(response.ok(), `GET voices failed: ${await response.text()}`).toBeTruthy();
	return ((await response.json()) as { models: { id: string; is_active: boolean }[] }).models;
}

async function expandVoice(voice: Locator): Promise<void> {
	const row = voice.locator('.lora-row');
	if ((await row.getAttribute('aria-expanded')) === 'false') await row.click();
}

async function openAdminVoices(page: Page): Promise<Locator> {
	await page.goto('/settings/users');
	await expect(
		page.getByRole('heading', { name: words['settingsSections.admin'], exact: true })
	).toBeVisible();
	const tabs = page.getByRole('combobox', { name: words['adminPage.sections'], exact: true });
	if (await tabs.count()) await tabs.selectOption('voices');
	else await page.getByRole('button', { name: words['adminPage.tabVoices'], exact: true }).click();
	const section = page
		.locator('section')
		.filter({ has: page.getByRole('heading', { name: words['adminVoices.heading'] }) });
	await expect(section).toBeVisible();
	return section;
}

/** Nothing reaches past the screen's side, and nothing is cut off inside the element. */
async function expectWrapped(element: Locator): Promise<void> {
	await expect
		.poll(() =>
			element.evaluate((node) => {
				const box = node.getBoundingClientRect();
				return (
					box.left >= 0 && box.right <= window.innerWidth && node.scrollWidth <= node.clientWidth
				);
			})
		)
		.toBe(true);
}

/** What the card of a cancelled training says while the worker has not let go of the voice. */
async function expectStopping(voice: Locator): Promise<void> {
	await expect(voice.locator('.status-badge')).toHaveText(words['voicesPage.statusCancelled']);
	await expect(voice.getByText(words['voiceDetail.trainingCancelled'])).toBeVisible();
	await expect(voice.getByText(words['voiceDetail.cancelWait'])).toBeVisible();
	await expect(
		voice.getByRole('button', { name: words['voiceDetail.trainVoice'], exact: true })
	).toBeDisabled();
	await expect(modelSelect(voice)).toBeDisabled();
	await expect(voice.locator('.banner')).toHaveCount(0);
	await expect(voice.locator('.cancel-training-btn')).toHaveCount(0);
}

/** A cancelled training that has stopped: the voice is a draft again and can be trained. */
async function expectStopped(voice: Locator): Promise<void> {
	await expect(voice.locator('.status-badge')).toHaveText(words['voicesPage.statusDraft'], {
		timeout: 30_000
	});
	await expect(voice.getByText(words['voiceDetail.trainingCancelled'])).toBeVisible();
	await expect(voice.getByText(words['voiceDetail.cancelWait'])).toBeHidden();
	await expect(
		voice.getByRole('button', { name: words['voiceDetail.trainVoice'], exact: true })
	).toBeEnabled();
	await expect(voice.locator('.banner')).toHaveCount(0);
}

test('a start refused in a tab that missed a change leaves the focus on what says why', async ({
	page,
	context,
	request,
	isMobile
}) => {
	test.setTimeout(120_000);
	if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
	const source = await seedVoiceTake(request);
	const voiceName = `E2E Stale Tab ${Date.now().toString(36)}`;
	const voiceIds: string[] = [];

	try {
		// Without its event stream this tab hears of nothing another one does.
		await page.route(`**${RESOURCE_EVENT_STREAM_PATH}*`, (route) => route.abort());
		await page.goto('/settings/voices');
		const created = await createVoice(page, voiceName);
		voiceIds.push(created.id);
		const voice = created.card;
		await addThreeSamples(voice, source.songTitle, HELD_TRAINING_CAPTION);
		await modelSelect(voice).selectOption('sft');

		const otherPage = await context.newPage();
		await otherPage.goto('/settings/voices');
		const otherVoice = otherPage.locator('.lora-card').filter({ hasText: voiceName });
		await expandVoice(otherVoice);
		await trainVoice(otherVoice, 'sft');
		await expect(otherVoice.locator('.training-progress')).toBeVisible();

		await voice.locator('.train-btn').press('Enter');
		await expect(voice.locator('.training-progress')).toBeFocused();

		await otherVoice.locator('.cancel-training-btn').click();
		await expectStopped(otherVoice);
		await page.reload();
		await expandVoice(voice);
		await expect(voice.locator('.train-btn')).toBeEnabled();
		otherPage.once('dialog', (dialog) => dialog.accept());
		await otherVoice.locator('.remove-btn').first().click();
		await expect(otherVoice.locator('.sample-list li')).toHaveCount(2);

		await voice.locator('.train-btn').press('Enter');
		await expect(voice.locator('.training-error')).toBeFocused();
		await expect(voice.locator('.train-btn')).toBeDisabled();
		await otherPage.close();
	} finally {
		await deleteVoiceProofData(request, voiceIds);
	}
});

test('a cancelled training reads as cancelled at once, after a reload and in a second tab, and the voice can be trained once it has stopped', async ({
	page,
	context,
	request,
	isMobile
}) => {
	test.setTimeout(120_000);
	if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
	const source = await seedVoiceTake(request);
	// A name as long as names go without a space to break at.
	const voiceName = `E2E-${Date.now().toString(36)}-`.padEnd(95, 'x');
	const voiceIds: string[] = [];

	try {
		await page.goto('/settings/voices');
		const created = await createVoice(page, voiceName);
		voiceIds.push(created.id);
		const voice = created.card;
		await addThreeSamples(voice, source.songTitle, HELD_TRAINING_CAPTION);

		const otherPage = await context.newPage();
		if (isMobile) await otherPage.setViewportSize({ width: 390, height: 844 });
		await otherPage.goto('/settings/voices');
		const otherVoice = otherPage.locator('.lora-card').filter({ hasText: voiceName });
		await expect(otherVoice.locator('.status-badge')).toHaveText(words['voicesPage.statusDraft']);

		await trainVoice(voice, 'sft');
		for (const card of [voice, otherVoice]) {
			await expect(card.locator('.status-badge')).toHaveText(words['voicesPage.statusTraining'], {
				timeout: 30_000
			});
		}
		await expect(
			voice.getByRole('button', { name: words['voiceDetail.trainButtonTraining'], exact: true })
		).toBeDisabled();
		await expandVoice(otherVoice);
		if (isMobile) {
			await expectWrapped(voice.locator('.lora-name'));
			await expect
				.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
				.toBe(true);
		}

		await voice.locator('.cancel-training-btn').click();
		await expectStopping(voice);
		await keepScreenshot('voice-cancelled-stopping', voice.locator('.training-progress'));
		await page.reload();
		await expandVoice(voice);
		await expectStopping(voice);
		await expectStopping(otherVoice);

		await expectStopped(voice);
		await expectStopped(otherVoice);
		await keepScreenshot('voice-cancelled-stopped', voice.locator('.training-progress'));
		await expect(page.getByText(words['voiceDetail.trainingFailed'])).toHaveCount(0);

		const deleteButton = voice.getByRole('button', {
			name: words['voicesPage.delete'],
			exact: true
		});
		await deleteButton.click();
		const deleteDialog = page.getByRole('dialog');
		await expect(deleteDialog).toContainText(
			words['voicesPage.deleteWarning']({ name: voiceName })
		);
		if (isMobile) await expectWrapped(deleteDialog);
		await page.keyboard.press('Escape');
		await expect(deleteDialog).toBeHidden();
		await expect(deleteButton).toBeFocused();
		await deleteButton.click();
		await deleteDialog
			.getByRole('button', { name: words['voicesPage.delete'], exact: true })
			.click();
		const deletedToast = page.getByText(words['voicesPage.deletedToast']({ name: voiceName }));
		await expect(deletedToast).toBeVisible();
		if (isMobile) await expectWrapped(deletedToast);
		await otherPage.close();
	} finally {
		await deleteVoiceProofData(request, voiceIds);
	}
});

test('the Voices override proves create, the choice of a model, mode binding, adapter effect, a failed retraining, deletion, waiting, progress, ready, failed, limits and admin visibility at desktop and 375px', async ({
	page,
	request,
	isMobile
}) => {
	test.setTimeout(180_000);
	if (isMobile) await page.setViewportSize({ width: 390, height: 844 });
	const source = await seedVoiceTake(request);
	const marker = Date.now().toString(36);
	const voiceName = `E2E Voice ${marker}`;
	const foreignVoiceName = `E2E Foreign Voice ${marker}`;
	const failedVoiceName = `E2E Failed Voice ${marker}`;
	const voiceIds: string[] = [];

	try {
		await page.goto('/settings/voices');
		const createdVoice = await createVoice(page, voiceName);
		voiceIds.push(createdVoice.id);
		const voice = createdVoice.card;
		await expect(voice.getByText(words['voiceDetail.noSamples']({ count: 3 }))).toBeVisible();
		const sampleFields = voice.locator('.sample-list textarea');
		await addThreeSamples(voice, source.songTitle);
		await expect(sampleFields.nth(0)).toHaveValue(source.caption);
		await expect(sampleFields.nth(1)).toHaveValue(source.lyrics);

		expect(source.caption).toBe(VOICES_OCCUPANCY_PROMPT);
		const generateJob = await queueGenerateForVoiceProof(request, source.songId, source.versionId);
		expect(generateJob.status).toBe('queued');
		await expect
			.poll(() => readJob(request, generateJob.id).then((job) => job.status))
			.toBe('running');
		const model = modelSelect(voice);
		const trainButton = voice.getByRole('button', {
			name: words['voiceDetail.trainVoice'],
			exact: true
		});
		const offered = await readVoiceModels(request);
		await expect(model.locator('option')).toHaveText([
			words['voiceDetail.modelChoose'],
			...offered.map(({ id }) => id.toUpperCase())
		]);
		await expect(model).toHaveValue('');
		await expect(voice.getByText(words['voiceDetail.modelConsequence'])).toBeVisible();
		await expect(trainButton).toBeDisabled();
		await keepScreenshot('voice-nothing-chosen', trainButton);
		const switchedOff = offered.find((candidate) => !candidate.is_active);
		if (!switchedOff) throw new Error('The stack has no model that is switched off');
		const offLine = words['voiceDetail.modelOff']({ model: switchedOff.id.toUpperCase() });
		await model.selectOption(switchedOff.id);
		await expect(voice.getByText(offLine)).toBeVisible();
		await expect(trainButton).toBeEnabled();
		await keepScreenshot('voice-switched-off-model', trainButton);
		await model.selectOption('sft');
		await expect(voice.getByText(offLine)).toBeHidden();
		await trainButton.click();
		await expect(model).toBeDisabled();
		await expect(voice.locator('.training-progress')).toBeFocused();
		await expect(model).toHaveValue('sft');
		await keepScreenshot('voice-training-locked', model);
		await expect(voice.getByText(words['voiceDetail.waiting'], { exact: true })).toBeVisible({
			timeout: 15_000
		});
		await expect(voice).toContainText(words['jobWait.queuedGenerations']);
		await expect(voice).toContainText('Position 1 in the queue');
		await expect(
			voice.getByText(
				new RegExp(`^${words['voiceDetail.epoch']({ current: '\\d+', total: '\\d+' })}$`)
			)
		).toBeVisible({ timeout: 35_000 });
		await expect(
			page.getByText(words['jobEnd.voiceTrainingCompleted']({ name: voiceName }))
		).toBeVisible({ timeout: 35_000 });
		await expect(voice.getByText(words['voicesPage.statusReady'], { exact: true })).toBeVisible({
			timeout: 40_000
		});
		await expect(voice.locator('.model-mode')).toHaveText('sft');

		const readyVoice = await readVoice(request, createdVoice.id);
		expect(readyVoice.status).toBe('ready');
		expect(readyVoice.storage_path).toBeTruthy();
		const readyJob = await readJob(request, trainingJobId(readyVoice));
		expect(readyJob.status).toBe('completed');

		const foreignVoice = await createVoice(page, foreignVoiceName);
		voiceIds.push(foreignVoice.id);
		await addThreeSamples(foreignVoice.card, source.songTitle);
		await trainVoice(foreignVoice.card, 'turbo');
		await waitForReadyVoice(request, foreignVoice.id);
		await page.goto('/settings/voices');
		const foreignVoiceCard = page.locator('.lora-card').filter({ hasText: foreignVoiceName });
		await expect(
			foreignVoiceCard.getByText(words['voicesPage.statusReady'], { exact: true })
		).toBeVisible();
		await expect(foreignVoiceCard.locator('.model-mode')).toHaveText('turbo');
		await expandVoice(foreignVoiceCard);
		await expect(modelSelect(foreignVoiceCard)).toHaveValue('turbo');
		const otherModel = await askToTrainAgain(foreignVoiceCard, 'xl-turbo');
		await expect(otherModel).toContainText(
			words['voiceDetail.retrainOtherModel']({ model: 'XL-TURBO', previous: 'TURBO' })
		);
		await keepScreenshot('voice-retrain-question', otherModel);
		await answerRetrain(otherModel, words['voiceDetail.trainAgain']);
		await expect(foreignVoiceCard.locator('.training-progress')).toBeFocused();
		await expect(foreignVoiceCard.locator('.model-mode')).toHaveText('xl-turbo', {
			timeout: 40_000
		});
		await expect(modelSelect(foreignVoiceCard)).toHaveValue('xl-turbo');

		const adapterSong = await seedVoiceAdapterComparisonSong(request, createdVoice.id);
		const baselineSong = await seedVoiceAdapterComparisonSong(request, null);
		const adapterGeneration = await queueVoiceAdapterComparison(
			request,
			adapterSong.songId,
			adapterSong.versionId,
			4242
		);
		const adapterTake = await waitForGeneratedTake(
			request,
			adapterSong.songId,
			adapterGeneration.id
		);
		const baselineGeneration = await queueVoiceAdapterComparison(
			request,
			baselineSong.songId,
			baselineSong.versionId,
			4242
		);
		const baselineTake = await waitForGeneratedTake(
			request,
			baselineSong.songId,
			baselineGeneration.id
		);
		expect(await readGeneratedWav(request, adapterTake)).not.toEqual(
			await readGeneratedWav(request, baselineTake)
		);

		const retrainedCard = page.locator('.lora-card').filter({ hasText: voiceName });
		await expandVoice(retrainedCard);
		await addUploadedSample(retrainedCard, FAILED_TRAINING_CAPTION, 'failed e2e lyrics', 4);
		await expect(modelSelect(retrainedCard)).toHaveValue('sft');
		const sameModel = await askToTrainAgain(retrainedCard, 'sft');
		await expect(sameModel).toContainText(words['voiceDetail.retrainSameModel']);
		await answerRetrain(sameModel, words['dialog.cancel']);
		const trainAgain = retrainedCard.getByRole('button', {
			name: words['voiceDetail.trainAgain'],
			exact: true
		});
		await expect(trainAgain).toBeFocused();
		const escaped = await askToTrainAgain(retrainedCard, 'sft');
		await page.keyboard.press('Escape');
		await expect(escaped).toBeHidden();
		await expect(trainAgain).toBeFocused();
		expect(await readVoice(request, createdVoice.id)).toMatchObject({
			status: 'ready',
			training_job_id: readyVoice.training_job_id
		});
		const tooLarge = await askToTrainAgain(retrainedCard, 'xl-base');
		await answerRetrain(tooLarge, words['voiceDetail.trainAgain']);
		const noMemory = words['voiceFailure.gpuOutOfMemory']({ model: 'XL-BASE' });
		await expect(retrainedCard).toContainText(noMemory, { timeout: 40_000 });
		await page.reload();
		await expandVoice(retrainedCard);
		await expect(retrainedCard).toContainText(noMemory);
		await expect(modelSelect(retrainedCard)).toHaveValue('xl-base');
		await expect(modelSelect(retrainedCard)).toBeEnabled();
		await expect(retrainedCard.locator('.model-mode')).toHaveText('sft');
		await keepScreenshot('voice-failed-retraining', modelSelect(retrainedCard));
		await expect(
			retrainedCard.getByText(words['voicesPage.statusReady'], { exact: true })
		).toBeVisible();
		const keptState = await readVoice(request, createdVoice.id);
		expect(keptState.status).toBe('ready');
		expect(keptState.storage_path).toBe(readyVoice.storage_path);
		expect(keptState).toMatchObject({ model_mode: 'sft', training_model: 'xl-base' });
		expect((await readJob(request, trainingJobId(keptState))).status).toBe('failed');

		await page.goto(`/album/${adapterSong.albumId}/${adapterSong.songSlug}`);
		await expect(page.getByRole('heading', { name: /E2E With Voice/ })).toBeVisible();
		if (isMobile) {
			await page.getByRole('tab', { name: words['songTabs.edit'], exact: true }).click();
			await test.info().attach('phone-recipe-collapsed', {
				body: await page.locator('.recipe-line').screenshot(),
				contentType: 'image/png'
			});
		}
		await page.locator('.recipe-line').click();
		if (isMobile) {
			await test.info().attach('phone-recipe-expanded', {
				body: await page
					.getByRole('region', { name: words['recipe.panel'], exact: true })
					.screenshot(),
				contentType: 'image/png'
			});
		}
		const picker = page.locator('.voice-picker .picker');
		await picker.click();
		const options = page.getByRole('listbox', { name: words['voicePicker.label'], exact: true });
		const matchingVoice = options.getByRole('option', { name: new RegExp(voiceName) });
		const foreignVoiceOption = options.getByRole('option', { name: new RegExp(foreignVoiceName) });
		await expect(matchingVoice).toContainText('sft');
		await expect(matchingVoice).toBeEnabled();
		await expect(foreignVoiceOption).toContainText('xl-turbo');
		await expect(foreignVoiceOption).toContainText(words['voicePicker.stateNotForModel']);
		await expect(foreignVoiceOption).toBeDisabled();

		await page.goto('/settings/voices');
		const readyVoiceCard = page.locator('.lora-card').filter({ hasText: voiceName });
		await readyVoiceCard
			.getByRole('button', { name: words['voicesPage.delete'], exact: true })
			.click();
		const deleteDialog = page.getByRole('dialog');
		await expect(
			deleteDialog.getByRole('heading', { name: words['voicesPage.deleteTitle'], exact: true })
		).toBeVisible();
		await expect(deleteDialog).toContainText(
			words['voicesPage.deleteWarning']({ name: voiceName })
		);
		await deleteDialog
			.getByRole('button', { name: words['voicesPage.delete'], exact: true })
			.click();

		await page.goto(`/album/${adapterSong.albumId}/${adapterSong.songSlug}`);
		if (isMobile) {
			await page.getByRole('tab', { name: words['songTabs.edit'], exact: true }).click();
		}
		await page.locator('.recipe-line').click();
		if (isMobile) {
			await expect(page.locator('.voice-picker .mobile-label')).toHaveText(
				words['voicePicker.mobileLabel']({ mode: 'sft' })
			);
		}
		const deletedPicker = page.locator('.voice-picker .picker');
		await deletedPicker.click();
		const deletedVoiceOption = page
			.getByRole('listbox', { name: words['voicePicker.label'], exact: true })
			.getByRole('option', {
				name: new RegExp(`${voiceName}.*${words['voicePicker.stateDeleted']}`)
			});
		await expect(deletedVoiceOption).toContainText(
			`${voiceName} ${words['voicePicker.optionUnavailable']({ state: words['voicePicker.stateDeleted'] })}`
		);
		await expect(deletedVoiceOption).toBeDisabled();
		await deletedPicker.click();
		if (isMobile) {
			await page.getByRole('tab', { name: new RegExp(`^${words['songTabs.takes']}`) }).click();
			const deletedVoiceTake = page.locator('.take-row').filter({ hasText: voiceName });
			await expect(deletedVoiceTake).toBeVisible();
			await deletedVoiceTake.locator('.take-summary').click();
			await expect(deletedVoiceTake).toHaveClass(/playing/);
		} else {
			const deletedVoiceTake = page.locator('.take-row').filter({ hasText: voiceName });
			await expect(deletedVoiceTake).toContainText(
				words['takeRow.voiceDeleted']({ name: voiceName })
			);
			await expect(deletedVoiceTake.locator('.take-summary')).toBeVisible();
		}

		await page.goto('/settings/voices');
		const failedVoice = await createVoice(page, failedVoiceName);
		voiceIds.push(failedVoice.id);
		await addThreeSamples(failedVoice.card, source.songTitle, FAILED_TRAINING_CAPTION);
		await trainVoice(failedVoice.card, 'xl-sft');
		await expect(
			failedVoice.card.getByText(words['voiceDetail.trainingFailed'], { exact: true })
		).toBeVisible({
			timeout: 15_000
		});
		await expect(failedVoice.card).toContainText(
			words['voiceFailure.gpuOutOfMemory']({ model: 'XL-SFT' })
		);
		await expect(modelSelect(failedVoice.card)).toHaveValue('xl-sft');
		const failedState = await readVoice(request, failedVoice.id);
		expect(failedState.status).toBe('failed');
		expect(failedState.error_message?.key).toBe('voiceFailure.gpuOutOfMemory');
		expect((await readJob(request, trainingJobId(failedState))).status).toBe('failed');

		const queuedVoiceOne = await createVoice(page, `E2E Queue One ${marker}`);
		voiceIds.push(queuedVoiceOne.id);
		await addThreeSamples(queuedVoiceOne.card, source.songTitle);
		const queuedVoiceTwo = await createVoice(page, `E2E Queue Two ${marker}`);
		voiceIds.push(queuedVoiceTwo.id);
		await addThreeSamples(queuedVoiceTwo.card, source.songTitle);
		const queueBlockingGenerate = await queueGenerateForVoiceProof(
			request,
			source.songId,
			source.versionId
		);
		expect(queueBlockingGenerate.status).toBe('queued');
		await expect
			.poll(() => readJob(request, queueBlockingGenerate.id).then((job) => job.status))
			.toBe('running');
		await expandVoice(queuedVoiceOne.card);
		await trainVoice(queuedVoiceOne.card, 'sft');
		await expandVoice(queuedVoiceTwo.card);
		await trainVoice(queuedVoiceTwo.card, 'sft');
		await expect(
			queuedVoiceTwo.card.getByText(words['voiceDetail.waiting'], { exact: true })
		).toBeVisible({
			timeout: 15_000
		});
		await expandVoice(failedVoice.card);
		const refusedStart = failedVoice.card.getByRole('button', {
			name: words['voiceDetail.trainAgain'],
			exact: true
		});
		await refusedStart.click();
		await expect(failedVoice.card.locator('.training-error')).toContainText(
			'Training queue is full'
		);
		await expect(refusedStart).toBeFocused();
		await expect
			.poll(() => readVoice(request, queuedVoiceOne.id).then((voice) => voice.status))
			.toBe('queued');
		await waitForReadyVoice(request, queuedVoiceOne.id);
		await waitForReadyVoice(request, queuedVoiceTwo.id);

		voiceIds.push(...(await seedVoiceDrafts(request, 6)));
		await page.getByRole('button', { name: words['voicesPage.newVoice'], exact: true }).click();
		await page
			.getByPlaceholder(words['voicesPage.namePlaceholder'])
			.fill(`E2E Voice Over Limit ${marker}`);
		await page.getByRole('button', { name: words['voicesPage.create'], exact: true }).click();
		await expect(page.locator('.create-error')).toContainText(
			'You have reached the limit of 10 voices.'
		);

		await page.screenshot({
			path: test.info().outputPath(`live-s55-${isMobile ? '390' : 'desktop'}.png`),
			fullPage: true
		});

		const adminVoices = await openAdminVoices(page);
		await expect(adminVoices).toContainText(foreignVoiceName);
		await expect(adminVoices).toContainText(failedVoiceName);
		await expect(adminVoices.getByRole('button')).toHaveCount(0);

		if (isMobile) {
			await expect
				.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
				.toBe(true);
		}
	} finally {
		await deleteVoiceProofData(request, voiceIds);
	}
});
