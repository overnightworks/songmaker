import adapter from '@sveltejs/adapter-static';
import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig, type Plugin } from 'vite';
import { LOGOUT_ADDRESS, SIGN_IN_START_PATH } from './src/lib/constants/auth.ts';
import { words as germanWords } from './src/lib/words/de.ts';
import { words as englishWords } from './src/lib/words/en.ts';
import type { Language } from './src/lib/words/index.ts';

const API_TARGET = process.env.SONGMAKER_API_TARGET;
const FONT_FILE_PATTERN = /\.woff2?$/;

function keepFontsAsFiles(filePath: string): false | undefined {
	return FONT_FILE_PATTERN.test(filePath) ? false : undefined;
}

// Only the dev server proxies; build, preview, check and install load this file without a target.
function requireApiTargetForDevServer(): Plugin {
	return {
		name: 'require-api-target-for-dev-server',
		configureServer() {
			if (!API_TARGET) {
				throw new Error(
					'SONGMAKER_API_TARGET is not set: point it at a probe stack (frontend/e2e/README.md, "Running it locally"), never the live stack on 8080'
				);
			}
		}
	};
}

// hooks.client.ts answers when a words chunk fails to load, so this one sentence per language sits
// in the entry bundle instead of in a chunk.
const routeErrorFailed: Record<Language, string> = {
	en: englishWords['routeError.failed'],
	de: germanWords['routeError.failed']
};

export const buildConstants = { __ROUTE_ERROR_FAILED__: JSON.stringify(routeErrorFailed) };

// Both are shared with vitest.config.ts so unit tests compile with the build's settings.
export const sveltekitOptions: Parameters<typeof sveltekit>[0] = {
	adapter: adapter({
		pages: 'build',
		assets: 'build',
		fallback: 'index.html'
	}),
	serviceWorker: {
		// Manual registration in +layout.svelte avoids CSP inline-script issues.
		register: false
	},
	dynamicCompileOptions: ({ filename }) =>
		filename.includes('node_modules') ? undefined : { runes: true }
};

export default defineConfig({
	plugins: [requireApiTargetForDevServer(), sveltekit(sveltekitOptions)],
	define: buildConstants,
	build: {
		sourcemap: process.env.BUILD_SOURCE_MAPS === 'true',
		assetsInlineLimit: keepFontsAsFiles
	},
	server: {
		proxy: {
			'/api': {
				target: API_TARGET,
				changeOrigin: true
			},
			'/ws': {
				target: API_TARGET,
				ws: true
			},
			'/audio': {
				target: API_TARGET,
				changeOrigin: true
			},
			'/shared': {
				target: API_TARGET,
				changeOrigin: true
			},
			[SIGN_IN_START_PATH]: {
				target: API_TARGET,
				changeOrigin: true
			},
			[LOGOUT_ADDRESS]: {
				target: API_TARGET,
				changeOrigin: true
			}
		}
	}
});
