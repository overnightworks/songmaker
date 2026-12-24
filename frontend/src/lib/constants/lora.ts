export const LORA_POLL_INTERVAL_MS = 5000;

export {
	USER_LORA_MIN_SAMPLES_FOR_TRAINING as LORA_MIN_SAMPLES_FOR_TRAINING,
	USER_LORA_MAX_SAMPLES as LORA_MAX_SAMPLES
} from '#lib/api/types.ts';

export const LORA_AUDIO_EXTENSIONS = ['.wav', '.mp3', '.flac'] as const;
