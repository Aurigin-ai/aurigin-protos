// Which WAVs an example client streams: `--audio-file` / `--audio-dir`.
//
// Every session-per-file client (client, fingerprint, replay, asr,
// orchestrator) takes the same two flags, in TypeScript and Python
// (`python/common/audio_input.py`):
//
//   --audio-file PATH   stream this one WAV (one session); wins over --audio-dir
//   --audio-dir DIR     stream every *.wav in DIR, sorted (one session each);
//                       default examples/audio/
//
// An empty result (no flag and no WAVs in examples/audio/) is not an
// error: each client then falls back to its own synthetic silence
// session. A flag pointing at something that doesn't exist is an error,
// so a typo doesn't silently stream silence.
//
// Single-file tools (phone-call, phone-call-burst) also name their input
// `--audio-file`; they don't take `--audio-dir`.

import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

/** examples/audio/ */
export const DEFAULT_AUDIO_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)), "..", "..", "audio",
);

function isFile(p: string): boolean {
  return fs.existsSync(p) && fs.statSync(p).isFile();
}

function isDir(p: string): boolean {
  return fs.existsSync(p) && fs.statSync(p).isDirectory();
}

/** The WAVs to stream, in order. Empty when nothing was found by default. */
export function resolveWavs(audioFile: string | null, audioDir: string | null): string[] {
  if (audioFile) {
    const file = path.resolve(audioFile);
    if (!isFile(file)) {
      console.error(`--audio-file ${audioFile}: no such file`);
      process.exit(1);
    }
    return [file];
  }
  let dir = DEFAULT_AUDIO_DIR;
  if (audioDir) {
    dir = path.resolve(audioDir);
    if (!isDir(dir)) {
      console.error(`--audio-dir ${audioDir}: not a directory`);
      process.exit(1);
    }
  }
  if (!isDir(dir)) return [];
  return fs.readdirSync(dir)
    .filter((f) => f.endsWith(".wav"))
    .sort()
    .map((f) => path.join(dir, f));
}
