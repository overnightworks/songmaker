// Leaving the co-writer mid-reply and coming back (issue #1014, operator
// ruling 26.09.2026: "Wechseln sollte keinen Einfluss darauf haben"). The
// message sent stays on screen with the thinking line, and the reply appears
// once the turn completes — without sending again; an unsent draft is still
// in the composer. Mobile project only: the co-writer is the phone song
// page's middle tab (#1016), and switching to Edit and Takes and back is the
// return this pins.
//
// CI's e2e stack sets a gateway it cannot reach, so a real turn ends at
// once with a named problem and cannot be left while it runs. The turn and
// the conversation it writes are therefore answered by `page.route`, playing
// the backend contract tests/songmaker_cli/test_conversation_api.py pins: the user message
// is in the conversation from the moment the turn starts, the conversation
// reports the turn running until it ends, and the reply joins it then.
//
// The message is sent with Enter from the composer; a tap on Send is pinned
// by phone-typing.spec.ts (#1063).
//
// A reply that arrives while Edit or Takes is shown is in view on return,
// unless the musician had scrolled up to read: then the chat is where they
// left it (#1063).
//
// Coming back to a turn that ended unanswered shows the retained message with
// Try again; the server answers that message when it is sent again instead of
// storing it twice, so a retry that fails too still shows it once. Only the
// newest message offers Try again: an older one sent again would be stored a
// second time.
//
// Once a newer message is answered, the chat shows what the conversation
// holds: an older failed message the server stored stays, without Try again,
// exactly as a reload shows it.
//
// The ⋯ menu names each conversation with its start time, so two started the
// same day read apart there and in the delete confirm, and keeps the active
// one first, the rest newest first, however the server orders a re-read list
// (#1090).

import { expect, test, type Page, type Route } from './coverage-test';
import { COWRITER_TURN_PATH } from '../src/lib/constants/cowriter';
import { boundingBoxes, nameStartingWith, ONLY_IN_SHELL, workspace } from './helpers';
import { bottomOf } from './menu-viewport';
import { readSeededLibrary } from './seed';
import { words } from '../src/lib/words/en';
import { kitWords } from './account-menu-words';

const CONVERSATION_ID = 'e2e-cowriter-return';
const SENT = 'Ja bitte, schreib den Refrain neu';
const REPLY = 'Erledigt. Der neue Refrain steht als neue Version.';
const CHAT_LIST_NAME = kitWords['helperChat.listLabel']({ name: words['cowriter.title'] });
const THINKING = kitWords['helperChat.thinking']({ name: words['cowriter.title'] });
// The speaker word, the mark and the reply sit in separate elements; the list item text starts with the speaker word.
const ANSWER_SHOWN = new RegExp(`AI\\s*${REPLY.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*$`);

// The problem frame the server ends a turn with when the agent did not
// run it; the panel words the named problem.
const RETRY_FAILURE_FRAME = {
	type: 'error',
	status: 503,
	problem: 'unavailable',
	retry_after_seconds: null
};
const RETRY_FAILURE = words['cowriterProblem.unavailable'];
const BUDGET_SPENT_FRAME = {
	type: 'error',
	status: 429,
	problem: 'budget_spent',
	retry_after_seconds: null
};
const BUDGET_SPENT_FAILURE = words['cowriterProblem.budgetSpent'];
const TRY_AGAIN = words['problemLine.tryAgain'];

type TurnState = 'idle' | 'running' | 'answered';
type ChatMessage = ReturnType<typeof chatMessage>;

interface ConversationState {
	messages: ChatMessage[];
	turnRunning: boolean;
}

function chatMessage(id: string, role: 'user' | 'assistant', content: string) {
	return { id, role, content, created_at: '2026-09-26T15:21:00+00:00' };
}

const sentMessage = chatMessage('e2e-sent', 'user', SENT);
const replyMessage = chatMessage('e2e-reply', 'assistant', REPLY);

function historyFor(state: TurnState) {
	if (state === 'idle') return [];
	if (state === 'running') return [sentMessage];
	return [sentMessage, replyMessage];
}

async function answerConversation(page: Page, read: () => ConversationState): Promise<void> {
	await page.route('**/api/conversations', (route: Route) => {
		const { messages } = read();
		return route.fulfill({
			json: {
				conversations:
					messages.length === 0
						? []
						: [
								{
									id: CONVERSATION_ID,
									title: null,
									message_count: messages.length,
									archived_at: null,
									created_at: '2026-09-26T15:20:00+00:00'
								}
							]
			}
		});
	});
	await page.route(`**/api/conversations/${CONVERSATION_ID}`, (route: Route) => {
		const { messages, turnRunning } = read();
		return route.fulfill({
			json: {
				conversation_id: CONVERSATION_ID,
				title: null,
				archived_at: null,
				messages,
				turn_running: turnRunning
			}
		});
	});
}

const EARLIER_EXCHANGES = 12;

// Long enough that the chat scrolls at 390 px, so where it stands shows.
const earlierHistory = Array.from({ length: EARLIER_EXCHANGES }, (_, exchange) => [
	chatMessage(`e2e-earlier-${exchange}-ask`, 'user', `Frühere Frage ${exchange + 1}`),
	chatMessage(`e2e-earlier-${exchange}-answer`, 'assistant', `Frühere Antwort ${exchange + 1}`)
]).flat();

function turnStream(event: object): string {
	return `data: ${JSON.stringify(event)}\n\n`;
}

async function openCowriterOnPickedSong(page: Page): Promise<void> {
	const library = readSeededLibrary();
	await page.goto(`/album/${library.albumId}`);
	await workspace(page)
		.getByRole('button', {
			name: words['songRow.openInEditor']({ title: library.pickedSongTitle })
		})
		.click();
	await expect(page.getByRole('heading', { name: library.pickedSongTitle })).toBeVisible();
	await showCowriterTab(page);
}

async function showCowriterTab(page: Page): Promise<void> {
	await page.getByRole('tab', { name: words['songTabs.cowriter'], exact: true }).click();
}

async function lookAtEditAndTakes(page: Page): Promise<void> {
	await page.getByRole('tab', { name: words['songTabs.edit'], exact: true }).click();
	await expect(page.getByPlaceholder(/Ask for a rewrite/)).toBeHidden();
	await page.getByRole('tab', { name: nameStartingWith(words['songTabs.takes']) }).click();
	await expect(page.getByPlaceholder(/Ask for a rewrite/)).toBeHidden();
}

/** The chat's messages in order. */
const chatMessages = (page: Page) =>
	page.getByRole('list', { name: CHAT_LIST_NAME }).getByRole('listitem');

/** Scrolls the chat the way a finger does: the panel hears it before the next step. */
async function scrollChatToTop(page: Page): Promise<void> {
	await page
		.getByRole('list', { name: CHAT_LIST_NAME })
		.locator('xpath=..')
		.evaluate(
			(chat) =>
				new Promise<void>((resolve) => {
					chat.addEventListener('scroll', () => resolve(), { once: true });
					chat.scrollTop = 0;
				})
		);
}

test.describe('co-writer return at phone width', { tag: ONLY_IN_SHELL.mobile }, () => {
	test('leaving mid-reply and coming back shows the message sent, then the reply', async ({
		page
	}) => {
		let turnState: TurnState = 'idle';
		let completeTurn = (): void => {};
		const turnCompleted = new Promise<void>((resolve) => {
			completeTurn = resolve;
		});

		await answerConversation(page, () => ({
			messages: historyFor(turnState),
			turnRunning: turnState === 'running'
		}));
		await page.route(`**${COWRITER_TURN_PATH}`, async (route: Route) => {
			turnState = 'running';
			await turnCompleted;
			const final = {
				type: 'final',
				conversation_id: CONVERSATION_ID,
				user_message: sentMessage,
				assistant_message: replyMessage
			};
			await route.fulfill({
				contentType: 'text/event-stream',
				body: `data: ${JSON.stringify(final)}\n\n`
			});
		});

		await openCowriterOnPickedSong(page);
		const composer = page.getByPlaceholder(/Ask for a rewrite/);
		await composer.fill(SENT);
		await composer.press('Enter');
		await expect(page.locator('.cowriter').getByRole('status').last()).toHaveText(THINKING);
		await expect.poll(() => turnState).toBe('running');

		await lookAtEditAndTakes(page);

		await showCowriterTab(page);
		await expect(page.getByText(SENT)).toBeVisible();
		await expect(page.locator('.cowriter').getByRole('status').last()).toHaveText(THINKING);
		await expect(page.getByRole('button', { name: kitWords['helperChat.send'] })).toBeDisabled();

		turnState = 'answered';
		completeTurn();

		await expect(page.getByText(REPLY)).toBeVisible();
		await expect(page.locator('.cowriter').getByRole('status').last()).toHaveText('');
		await expect(page.getByText(SENT)).toHaveCount(1);
	});

	test('an unsent message waits in the composer while Edit and Takes are looked at', async ({
		page
	}) => {
		const draft = 'Noch nicht gesendet: der zweite Vers';
		await answerConversation(page, () => ({ messages: [], turnRunning: false }));

		await openCowriterOnPickedSong(page);
		await page.getByPlaceholder(/Ask for a rewrite/).fill(draft);
		await lookAtEditAndTakes(page);
		await showCowriterTab(page);

		await expect(page.getByPlaceholder(/Ask for a rewrite/)).toHaveValue(draft);
	});

	test('a conversation list that cannot be read still leaves the composer at the bottom of the column', async ({
		page
	}) => {
		await page.route('**/api/conversations', (route: Route) =>
			route.fulfill({ status: 500, json: { detail: 'unavailable' } })
		);

		await openCowriterOnPickedSong(page);
		await expect(
			page.getByRole('alert').filter({ hasText: words['cowriter.historyUnavailable'] })
		).toBeVisible();

		const [column, field] = await boundingBoxes(
			page.locator('.cowriter'),
			page.getByPlaceholder(/Ask for a rewrite/)
		);
		const composerPadding = 8;
		expect(bottomOf(column) - bottomOf(field)).toBeLessThanOrEqual(composerPadding);
	});

	test('retrying the unanswered message it came back to shows it once when the retry fails too', async ({
		page
	}) => {
		let retried = false;
		await answerConversation(page, () => ({ messages: [sentMessage], turnRunning: false }));
		await page.route(`**${COWRITER_TURN_PATH}`, (route: Route) => {
			retried = true;
			return route.fulfill({
				contentType: 'text/event-stream',
				body: `data: ${JSON.stringify(RETRY_FAILURE_FRAME)}\n\n`
			});
		});

		await openCowriterOnPickedSong(page);
		await expect(page.getByText(SENT)).toHaveCount(1);
		await page.getByRole('button', { name: TRY_AGAIN }).click();

		await expect.poll(() => retried).toBe(true);
		await expect(page.getByText(RETRY_FAILURE)).toBeVisible();
		await expect(page.getByText(SENT)).toHaveCount(1);
		await expect(page.getByRole('button', { name: TRY_AGAIN })).toHaveCount(1);
	});

	test('a turn the budget refuses names the budget, never an outage, and offers Try again', async ({
		page
	}) => {
		await answerConversation(page, () => ({ messages: [], turnRunning: false }));
		await page.route(`**${COWRITER_TURN_PATH}`, (route: Route) =>
			route.fulfill({ contentType: 'text/event-stream', body: turnStream(BUDGET_SPENT_FRAME) })
		);

		await openCowriterOnPickedSong(page);
		const composer = page.getByPlaceholder(/Ask for a rewrite/);
		await composer.fill(SENT);
		await composer.press('Enter');

		await expect(page.getByText(BUDGET_SPENT_FAILURE)).toBeVisible();
		await expect(page.getByText(RETRY_FAILURE)).toHaveCount(0);
		await expect(page.getByRole('button', { name: TRY_AGAIN })).toHaveCount(1);
	});

	test('a failed message followed by a newer failed one no longer offers Try again', async ({
		page
	}) => {
		const older = 'Erste Nachricht, die scheitert';
		const newer = 'Zweite Nachricht, die auch scheitert';
		await answerConversation(page, () => ({ messages: [], turnRunning: false }));
		await page.route(`**${COWRITER_TURN_PATH}`, (route: Route) => {
			return route.fulfill({
				contentType: 'text/event-stream',
				body: `data: ${JSON.stringify(RETRY_FAILURE_FRAME)}\n\n`
			});
		});

		await openCowriterOnPickedSong(page);
		const composer = page.getByPlaceholder(/Ask for a rewrite/);
		const tryAgain = page.getByRole('button', { name: TRY_AGAIN });
		await composer.fill(older);
		await composer.press('Enter');
		await expect(tryAgain).toHaveCount(1);
		await composer.fill(newer);
		await composer.press('Enter');

		const errorRowBelow = (text: string) => chatMessages(page).filter({ hasText: text });
		await expect(errorRowBelow(newer).getByRole('button', { name: TRY_AGAIN })).toHaveCount(1);
		await expect(errorRowBelow(older).getByRole('button', { name: TRY_AGAIN })).toHaveCount(0);
		await expect(tryAgain).toHaveCount(1);
	});

	test('a failed message stays once a newer one is answered, the same after a reload', async ({
		page
	}) => {
		const failed = 'Erste Nachricht, die scheitert';
		const stored: ChatMessage[] = [];
		await answerConversation(page, () => ({ messages: stored, turnRunning: false }));
		await page.route(`**${COWRITER_TURN_PATH}`, (route: Route) => {
			const { message } = route.request().postDataJSON() as { message: string };
			const userMessage = chatMessage(`e2e-user-${stored.length}`, 'user', message);
			stored.push(userMessage);
			if (message === failed) {
				return route.fulfill({
					contentType: 'text/event-stream',
					body: turnStream(RETRY_FAILURE_FRAME)
				});
			}
			stored.push(replyMessage);
			return route.fulfill({
				contentType: 'text/event-stream',
				body: turnStream({
					type: 'final',
					conversation_id: CONVERSATION_ID,
					user_message: userMessage,
					assistant_message: replyMessage
				})
			});
		});

		await openCowriterOnPickedSong(page);
		const composer = page.getByPlaceholder(/Ask for a rewrite/);
		const tryAgain = page.getByRole('button', { name: TRY_AGAIN });
		await composer.fill(failed);
		await composer.press('Enter');
		await expect(tryAgain).toHaveCount(1);
		await composer.fill(SENT);
		await composer.press('Enter');

		const chat = chatMessages(page);
		const shown = [failed, SENT, ANSWER_SHOWN];
		await expect(chat).toHaveCount(shown.length);
		await expect(chat).toContainText(shown);
		await expect(tryAgain).toHaveCount(0);

		await openCowriterOnPickedSong(page);
		await expect(chat).toHaveCount(shown.length);
		await expect(chat).toContainText(shown);
		await expect(tryAgain).toHaveCount(0);
	});
	test('two conversations started the same day read apart and keep their order after a turn', async ({
		page
	}) => {
		const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();
		const stored: ChatMessage[] = earlierHistory.slice(0, 2);
		const running = {
			id: CONVERSATION_ID,
			title: null,
			archived_at: null,
			created_at: minutesAgo(2),
			updated_at: minutesAgo(2),
			last_message_at: null
		};
		const archived = {
			id: 'e2e-cowriter-archived',
			title: null,
			message_count: 2,
			archived_at: minutesAgo(3),
			created_at: minutesAgo(4),
			updated_at: minutesAgo(3),
			last_message_at: null
		};
		let listReads = 0;
		await page.route('**/api/conversations', (route: Route) => {
			listReads += 1;
			const current = { ...running, message_count: stored.length };
			return route.fulfill({
				json: { conversations: listReads === 1 ? [archived, current] : [current, archived] }
			});
		});
		await page.route(`**/api/conversations/${CONVERSATION_ID}`, (route: Route) =>
			route.fulfill({
				json: {
					conversation_id: CONVERSATION_ID,
					title: null,
					archived_at: null,
					messages: stored,
					turn_running: false
				}
			})
		);
		await page.route(`**${COWRITER_TURN_PATH}`, (route: Route) => {
			stored.push(sentMessage, replyMessage);
			return route.fulfill({
				contentType: 'text/event-stream',
				body: turnStream({
					type: 'final',
					conversation_id: CONVERSATION_ID,
					user_message: sentMessage,
					assistant_message: replyMessage
				})
			});
		});
		const menuButton = page.getByRole('button', { name: words['cowriter.conversationMenu'] });
		const rowNames = page.locator('.convo-menu .conv-title');
		const sameDayNames = [/^Conversation since .+ \d\d:\d\d$/, /^Archived · .+ \d\d:\d\d$/];

		await openCowriterOnPickedSong(page);
		await menuButton.click();
		await expect(rowNames).toHaveText(sameDayNames);
		const firstNames = await rowNames.allTextContents();
		await page.keyboard.press('Escape');
		const composer = page.getByPlaceholder(/Ask for a rewrite/);
		await composer.fill(SENT);
		await composer.press('Enter');
		await expect(chatMessages(page).last()).toContainText(ANSWER_SHOWN);
		await expect.poll(() => listReads).toBeGreaterThan(1);
		await menuButton.click();

		await expect(rowNames).toHaveText(firstNames);
		await page.getByRole('menuitem', { name: words['cowriter.deleteConversation'] }).last().click();
		await expect(
			page
				.getByRole('dialog', { name: words['cowriter.deleteConversationTitle'] })
				.getByRole('listitem')
		).toHaveText(`${firstNames[1]} · 2 msgs`);
	});
	for (const { musician, scrolledUp, inView, outOfView } of [
		{
			musician: 'following the newest message',
			scrolledUp: false,
			inView: REPLY,
			outOfView: earlierHistory[0].content
		},
		{
			musician: 'who scrolled up to read',
			scrolledUp: true,
			inView: earlierHistory[0].content,
			outOfView: REPLY
		}
	]) {
		test(`a reply that arrived while Edit was shown: a musician ${musician} finds the chat where they expect it`, async ({
			page
		}) => {
			let turnState: TurnState = 'idle';
			let completeTurn = (): void => {};
			const turnCompleted = new Promise<void>((resolve) => {
				completeTurn = resolve;
			});
			await answerConversation(page, () => ({
				messages: [...earlierHistory, ...historyFor(turnState)],
				turnRunning: turnState === 'running'
			}));
			await page.route(`**${COWRITER_TURN_PATH}`, async (route: Route) => {
				turnState = 'running';
				await turnCompleted;
				await route.fulfill({
					contentType: 'text/event-stream',
					body: turnStream({
						type: 'final',
						conversation_id: CONVERSATION_ID,
						user_message: sentMessage,
						assistant_message: replyMessage
					})
				});
			});

			await openCowriterOnPickedSong(page);
			const composer = page.getByPlaceholder(/Ask for a rewrite/);
			await composer.fill(SENT);
			await composer.press('Enter');
			await expect.poll(() => turnState).toBe('running');
			if (scrolledUp) await scrollChatToTop(page);

			await page.getByRole('tab', { name: words['songTabs.edit'], exact: true }).click();
			const replyStored = page.waitForResponse(
				(response) =>
					response.url().endsWith(`/api/conversations/${CONVERSATION_ID}`) &&
					turnState === 'answered'
			);
			turnState = 'answered';
			completeTurn();
			await replyStored;
			await showCowriterTab(page);

			await expect(page.getByText(inView, { exact: true })).toBeInViewport();
			await expect(page.getByText(outOfView, { exact: true })).not.toBeInViewport();
		});
	}
});
