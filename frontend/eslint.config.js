import eslint from '@eslint/js';
import prettier from 'eslint-config-prettier';
import svelte from 'eslint-plugin-svelte';
import globals from 'globals';
import ts from 'typescript-eslint';

// #925 G2. lib/api is the transport: it reports what the server answered and
// never reaches into stores, components, services, history or the router.
// After a leading `./`, a `.` or `..` path segment is refused wherever it
// stands, so no path can step out and back in; dots inside a name are fine.
// A module in a lib/api subfolder imports upwards as `#lib/api/…`. Forms whose
// target cannot be read from the source -- import(), an import() type,
// import.meta.glob -- are refused outright rather than checked.
// The wire shapes come from the generator: a hand-written interface or object
// type in lib/api is a twin of an api_models model that drifts unseen; a
// frontend-only call shape has no snake_case key. types.ts is the
// generator's own output, so its block keeps only the transport selectors.
// The transport block must stay the last one that sets no-restricted-imports
// for these files; the later no-restricted-syntax block re-states the
// transport selectors and KIT_HISTORY_LAYOUT_SYNTAX, because a later block
// replaces its options.
const PATH_SEGMENT = String.raw`(?!\.\.?(?:/|$))[\w.+-]+`;
const PATH = `${PATH_SEGMENT}(?:/${PATH_SEGMENT})*`;
const TRANSPORT_MAY_IMPORT = [
	String.raw`\./${PATH}`,
	String.raw`#lib/api/${PATH}`,
	String.raw`#lib/constants/${PATH}`,
	String.raw`#lib/routes/${PATH}`,
	String.raw`#lib/utils/recency\.ts`,
	String.raw`#lib/utils/page-words\.ts`,
	String.raw`(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*(?:/${PATH})?`
];
const OUTSIDE_THE_TRANSPORT = `^(?!(?:${TRANSPORT_MAY_IMPORT.join('|')})$)`;
const TRANSPORT_LAYER_MESSAGE =
	'lib/api is the transport (#925 G2): import only from ./, #lib/api, #lib/constants/, ' +
	'#lib/routes/, #lib/utils/recency, #lib/utils/page-words or a package, with no "." or ".." path segment ' +
	'after a leading "./". Hand the app what it needs through a reaction it installs.';
const TRANSPORT_LOADS_NOTHING_LAZILY =
	'lib/api is the transport (#925 G2): import() hides its target from lint. ' +
	'Write a static `import` from an allowed module instead.';
const TRANSPORT_TYPES_ARE_IMPORTED_BY_NAME =
	'lib/api is the transport (#925 G2): an import() type hides its target from lint. ' +
	"Write `import type { X } from '…'` beside the other imports instead.";
const TRANSPORT_READS_NO_IMPORT_META =
	'lib/api is the transport (#925 G2): import.meta (import.meta.glob included) ' +
	'reaches modules lint cannot read. Keep it out of lib/api.';
const TRANSPORT_SYNTAX = [
	{ selector: 'ImportExpression', message: TRANSPORT_LOADS_NOTHING_LAZILY },
	{ selector: 'TSImportType', message: TRANSPORT_TYPES_ARE_IMPORTED_BY_NAME },
	{ selector: "MetaProperty[meta.name='import']", message: TRANSPORT_READS_NO_IMPORT_META }
];
// SvelteKit's history-entry layout is private and changes between majors: only
// the app's one reader and the tests' one router fake may name its keys.
const KIT_HISTORY_LAYOUT_SYNTAX = [
	'Literal[value=/^sveltekit:/]',
	'TemplateElement[value.raw=/^sveltekit:/]'
].map((selector) => ({
	selector,
	message:
		"SvelteKit's history-entry layout is private: read it through lib/history/routerHistoryState.ts, " +
		'and build entries in tests with lib/test-utils/router-history-layout.ts.'
}));
const NO_HAND_WRITTEN_WIRE_SHAPE =
	'lib/api declares no wire shape: import the generated type from ./types, ' +
	'or add the model to api_models.';
// Wire bodies are the api_models models, whose keys are snake_case; a shape
// with only camelCase or single-word keys is a call argument or transport state.
const SNAKE_CASE_KEY = 'TSPropertySignature > Identifier.key[name=/[a-z0-9]_[a-z0-9]/]';
const WIRE_SHAPE_SYNTAX = ['TSInterfaceDeclaration', 'TSTypeLiteral'].map((node) => ({
	selector: `${node}:has(${SNAKE_CASE_KEY})`,
	message: NO_HAND_WRITTEN_WIRE_SHAPE
}));

// #925 G3. Only the transport calls fetch and sends an XMLHttpRequest; the named media owners and service worker
// retain their direct reads. Only lib/api opens a server stream (EventSource) or
// sends a beacon. Tests stub the boundary.
// checkGlobalObject also refuses window.fetch, globalThis.fetch and self.fetch.
// #1006 H6d. Only lib/history/historyController.ts writes or traverses history; tests
// drive and fake the browser's history. checkGlobalObject also refuses window.history.
// goto(..., { replaceState }) stays allowed. The import rule below sits before the
// lib/api block, which stays the last to set no-restricted-imports.
// Keep these the last blocks setting no-restricted-globals for these files: a later
// block replaces its options, so each file set lists every global it refuses.
const RAW_FETCH_MESSAGE =
	'Only lib/api/fetch.ts calls fetch (#925 G3): call a lib/api function, or add one there.';
const RAW_HISTORY_MESSAGE =
	'Only lib/history/historyController.ts writes or traverses history (#1006): ' +
	'call a controller function, or add one there.';
const CONSTANTS_CATCH_ALL_MESSAGE =
	'There is no catch-all constants module: import from the owning domain module, ' +
	'#lib/constants/<domain>.ts.';
const RAW_FETCH = { name: 'fetch', message: RAW_FETCH_MESSAGE };
const RAW_HISTORY = { name: 'history', message: RAW_HISTORY_MESSAGE };
const RAW_EVENT_SOURCE = {
	name: 'EventSource',
	message:
		'Only lib/api opens a server stream: call openJobEventStream or openResourceEventStream, or add an opener there.'
};
const RAW_XHR = {
	name: 'XMLHttpRequest',
	message:
		'Only lib/api/fetch.ts sends an XMLHttpRequest (#925 G3): call apiUpload or another lib/api function.'
};
const RAW_BEACON = {
	property: 'sendBeacon',
	message: 'Only lib/api reaches the server: call a lib/api function, or add one there.'
};
const refusedGlobals = (...globals) => ['error', { globals, checkGlobalObject: true }];

export default ts.config(
	{ linterOptions: { reportUnusedDisableDirectives: 'error' } },
	eslint.configs.recommended,
	...ts.configs.strict,
	...svelte.configs.recommended,
	prettier,
	...svelte.configs.prettier,
	{
		languageOptions: {
			globals: {
				...globals.browser,
				...globals.node
			}
		}
	},
	{
		files: ['**/*.svelte', '**/*.svelte.ts'],
		languageOptions: {
			parserOptions: {
				parser: ts.parser
			}
		}
	},
	{
		rules: {
			'@typescript-eslint/no-unused-vars': [
				'error',
				{ argsIgnorePattern: '^_', varsIgnorePattern: '^_' }
			]
		}
	},
	{
		files: ['src/**'],
		ignores: ['src/lib/history/historyController.ts', 'src/**/*.test.ts', 'src/lib/test-utils/**'],
		rules: {
			'no-restricted-imports': [
				'error',
				{
					paths: [
						{
							name: '$app/navigation',
							importNames: ['pushState', 'replaceState'],
							message: RAW_HISTORY_MESSAGE
						},
						{
							name: '#lib/constants.ts',
							message: CONSTANTS_CATCH_ALL_MESSAGE
						}
					]
				}
			]
		}
	},
	{
		files: ['src/**', 'e2e/**'],
		ignores: [
			'src/lib/history/routerHistoryState.ts',
			'src/lib/test-utils/router-history-layout.ts'
		],
		rules: { 'no-restricted-syntax': ['error', ...KIT_HISTORY_LAYOUT_SYNTAX] }
	},
	{
		// A spec's page records the run's browser coverage only through the fixture's test.
		files: ['e2e/**/*.spec.ts'],
		rules: {
			'no-restricted-imports': [
				'error',
				{
					paths: [
						{
							name: '@playwright/test',
							importNames: ['test', 'expect'],
							message:
								"Import test and expect from './coverage-test' so the spec's page is covered."
						}
					]
				}
			]
		}
	},
	{
		files: ['src/lib/api/**'],
		ignores: ['src/lib/api/**/*.test.ts'],
		rules: {
			'no-restricted-imports': [
				'error',
				{
					patterns: [
						{ regex: OUTSIDE_THE_TRANSPORT, caseSensitive: true, message: TRANSPORT_LAYER_MESSAGE }
					]
				}
			],
			'no-restricted-syntax': [
				'error',
				...TRANSPORT_SYNTAX,
				...WIRE_SHAPE_SYNTAX,
				...KIT_HISTORY_LAYOUT_SYNTAX
			]
		}
	},
	{
		// The wire shapes are declared here by definition: generated by scripts/generate_types.py.
		files: ['src/lib/api/types.ts'],
		rules: { 'no-restricted-syntax': ['error', ...TRANSPORT_SYNTAX, ...KIT_HISTORY_LAYOUT_SYNTAX] }
	},
	{
		files: ['src/**'],
		ignores: [
			'src/lib/api/**',
			'src/lib/services/audioPlayer.svelte.ts',
			'src/service-worker.ts',
			'src/lib/history/historyController.ts',
			'src/**/*.test.ts',
			'src/lib/test-utils/**'
		],
		rules: {
			'no-restricted-globals': refusedGlobals(RAW_FETCH, RAW_HISTORY, RAW_EVENT_SOURCE, RAW_XHR)
		}
	},
	{
		files: ['src/lib/api/**'],
		ignores: ['src/lib/api/fetch.ts', 'src/lib/api/**/*.test.ts'],
		rules: { 'no-restricted-globals': refusedGlobals(RAW_FETCH, RAW_HISTORY, RAW_XHR) }
	},
	{
		files: ['src/lib/api/fetch.ts'],
		ignores: ['src/**/*.test.ts'],
		rules: { 'no-restricted-globals': refusedGlobals(RAW_HISTORY) }
	},
	{
		files: ['src/lib/services/audioPlayer.svelte.ts', 'src/service-worker.ts'],
		ignores: ['src/**/*.test.ts'],
		rules: { 'no-restricted-globals': refusedGlobals(RAW_HISTORY, RAW_EVENT_SOURCE, RAW_XHR) }
	},
	{
		files: ['src/lib/history/historyController.ts', 'src/lib/test-utils/**'],
		ignores: ['src/**/*.test.ts'],
		rules: { 'no-restricted-globals': refusedGlobals(RAW_FETCH, RAW_EVENT_SOURCE, RAW_XHR) }
	},
	{
		files: ['src/**'],
		ignores: ['src/lib/api/**', 'src/**/*.test.ts', 'src/lib/test-utils/**'],
		rules: { 'no-restricted-properties': ['error', RAW_BEACON] }
	},
	{
		ignores: [
			'build/',
			'.svelte-kit/',
			'dist/',
			'playwright-report/',
			'test-results/',
			'blob-report/',
			'e2e/.artifacts/'
		]
	}
);
