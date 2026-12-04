// Minimal gRPC client using the generated @aurigin/protos package.
//
// Opens one session per WAV: `--audio-file PATH` (one), `--audio-dir DIR`
// (every *.wav), or by default every .wav in `examples/audio/`, and
// streams its PCM through DetectDeepfake. With no WAVs it streams 3 s of
// silence as a connectivity smoke-test.
//
// CLI:
//   npm run client -- [--target HOST:PORT] [--audio-file PATH | --audio-dir DIR]
//   tsx client.ts [--target HOST:PORT] [--audio-file PATH | --audio-dir DIR]

import * as path from "node:path";
import {
  DeepfakeDetectionClient,
  type DetectDeepfakeRequest,
  type DetectDeepfakeResponse,
} from "@aurigin/protos/aurigin/deepfake_detection/v1/deepfake_detection";
import { AudioCodec } from "@aurigin/protos/aurigin/media/v1/audio_frame";
import {
  type ChunkRow, ResultCSV, type WavData,
  channelCredentials, readWav, resolveWavs, transportLabel,
} from "./common/index.js";


const DEFAULT_RATE = 16000;
const CHANNELS = 1;
const CHUNK_MS = 500;
// 5 s — matches the dfs default analysis_interval_s=5.0 so the fallback
// fires at least one analysis window in CI.
const SILENCE_CHUNKS = 10;

function* silentChunks(): Generator<DetectDeepfakeRequest> {
  yield { createSessionRequest: {} };
  let ptsNs = 0n;
  for (let i = 0; i < SILENCE_CHUNKS; i++) {
    const samples = Math.floor((DEFAULT_RATE * CHUNK_MS) / 1000);
    const chunk = Buffer.alloc(samples * CHANNELS * 2);
    yield {
      audioFrame: {
        codec: AudioCodec.AUDIO_CODEC_S16LE,
        sampleRateHz: DEFAULT_RATE,
        channels: CHANNELS,
        payload: chunk,
        ptsNs,
      },
    };
    ptsNs += BigInt(CHUNK_MS) * 1_000_000n;
  }
}

function* wavChunks(wav: WavData): Generator<DetectDeepfakeRequest> {
  const framesPerChunk = Math.floor((wav.rate * CHUNK_MS) / 1000);
  const bytesPerFrame = wav.bytesPerSample * wav.channels;
  const bytesPerChunk = framesPerChunk * bytesPerFrame;
  yield { createSessionRequest: {} };
  let ptsNs = 0n;
  for (let i = 0; i < wav.samples.length; i += bytesPerChunk) {
    const chunk = wav.samples.subarray(i, Math.min(i + bytesPerChunk, wav.samples.length));
    const actualFrames = chunk.length / bytesPerFrame;
    yield {
      audioFrame: {
        codec: wav.audioCodec,
        sampleRateHz: wav.rate,
        channels: wav.channels,
        payload: chunk,
        ptsNs,
      },
    };
    ptsNs += BigInt(Math.round((actualFrames / wav.rate) * 1e9));
  }
}

function runSession(
  client: DeepfakeDetectionClient,
  iter: Iterable<DetectDeepfakeRequest>,
  label: string,
  csv: ResultCSV | null = null,
): Promise<void> {
  return new Promise((resolve, reject) => {
    console.log(`\n=== ${label} ===`);
    let sessionId = "";
    const chunks: ChunkRow[] = [];
    let audioDurationMs = 0;
    // Sentinel `no_final_result` is distinct from the legitimate server-side
    // `unknown` label (AnalysisLabel.UNKNOWN, emitted when analysisCount==0).
    // Overwritten below when FinalResult arrives; if it never does, the CSV
    // row shows `no_final_result` so ops can distinguish "session was killed
    // / stream errored" from "session ran but was empty".
    let globalResult = "no_final_result";
    // Wallclock from right before the bidi opens to FinalResult-received.
    // Captures network + server-side work + client-side iteration cost — the
    // "user-perceived" latency for processing this file.
    const tStart = performance.now();

    const call = client.detectDeepfake();
    call.on("data", (response: DetectDeepfakeResponse) => {
      if (response.createSessionResponse) {
        const ack = response.createSessionResponse;
        sessionId = ack.sessionId;
        console.log(`Session: ${sessionId}`);
        if (ack.modelName || ack.modelVersion) {
          console.log(`Model:   ${ack.modelName || "?"}@${ack.modelVersion || "?"}`);
        }
      } else if (response.analysisResult) {
        const r = response.analysisResult;
        chunks.push({
          offsetMs: Number(r.audioOffsetMs),
          durationMs: Number(r.durationMs),
          score: r.score,
          confidence: r.confidence,
          label: r.label,
        });
        console.log(
          `Analysis | offset=${r.audioOffsetMs}ms | duration=${r.durationMs}ms | score=${r.score.toFixed(3)} ` +
            `| label=${r.label} | confidence=${r.confidence.toFixed(2)} | silence=${r.silencePct.toFixed(0)}%`,
        );
      } else if (response.finalResult) {
        const f = response.finalResult;
        audioDurationMs = Number(f.totalAudioMs);
        globalResult = f.overallLabel;
        console.log(
          `FINAL    | total=${f.totalAudioMs}ms | score=${f.overallScore.toFixed(3)} | label=${f.overallLabel} ` +
            `| analyses=${f.analysisCount} | silence_mean=${f.silencePctMean.toFixed(0)}% ` +
            `| wall=${f.wallMs}ms | rtf=${f.rtf.toFixed(3)}`,
        );
      }
    });
    call.on("end", () => {
      const processingTimeMs = performance.now() - tStart;
      if (csv) {
        csv.writeSession(
          label, sessionId, chunks, audioDurationMs, globalResult,
          processingTimeMs,
        );
      }
      resolve();
    });
    call.on("error", reject);
    for (const req of iter) call.write(req);
    call.end();
  });
}

function parseFlag(argv: string[], flag: string): string | null {
  const i = argv.indexOf(flag);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : null;
}

async function main() {
  const argv = process.argv.slice(2);
  const target = parseFlag(argv, "--target") ?? "localhost:50051";
  const csvPath = parseFlag(argv, "--csv");

  const wavs = resolveWavs(parseFlag(argv, "--audio-file"), parseFlag(argv, "--audio-dir"));

  console.error(`# transport=${transportLabel()}`);

  let csv: ResultCSV | null = null;
  if (csvPath) {
    csv = new ResultCSV(csvPath);
    console.error(`# csv=${csvPath}`);
  }

  const client = new DeepfakeDetectionClient(target, channelCredentials());
  try {
    if (wavs.length === 0) {
      await runSession(client, silentChunks(), "silence (5 s @ 16 kHz)", csv);
    } else {
      for (const wavPath of wavs) {
        // Pre-validate before opening the stream. If readWav throws
        // (mislabeled .wav file, unsupported format, broken header), we'd
        // otherwise surface a cryptic
        //   Error: 13 INTERNAL: Received RST_STREAM
        // because the throw fires after the gRPC call has started. Catching
        // here lets us print a clear skip line and keep going through the dir.
        let wav: WavData;
        try {
          wav = readWav(wavPath);
        } catch (err) {
          console.log(`\n=== ${path.basename(wavPath)} ===\nSKIPPED: ${(err as Error).message}`);
          continue;
        }
        await runSession(client, wavChunks(wav), path.basename(wavPath), csv);
      }
    }
  } finally {
    client.close();
    if (csv) await csv.close();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
