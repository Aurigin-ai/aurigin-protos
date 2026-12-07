// Shared TLS settings for the example clients — same names as the simulators.
//
//   TLS_MODE         none | tls | mtls. Unset: TLS when the CA file exists
//                    (examples/certs/server.crt by default), else plaintext.
//   TLS_CA           CA that verifies the server   (default examples/certs/server.crt)
//   TLS_CLIENT_CERT  client certificate for mtls    (default examples/certs/client.crt)
//   TLS_CLIENT_KEY   client private key for mtls    (default examples/certs/client.key)
//
// One `TLS_MODE=mtls` in the environment therefore configures a simulator
// and a client alike. An explicit `tls` / `mtls` with a missing file stops
// the client with a message naming it, like the simulators. Python twin:
// examples/python/common/tls.py.

import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

import { credentials, type ChannelCredentials } from "@grpc/grpc-js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
// __dirname → examples/typescript/common/. Up twice to examples/, then certs/.
const DEFAULT_TLS_DIR = path.resolve(__dirname, "..", "..", "certs");
const MODES = ["none", "tls", "mtls"] as const;
type TlsMode = (typeof MODES)[number];

function envPath(name: string, fallback: string): string {
  const value = (process.env[name] ?? "").trim();
  return value || path.join(DEFAULT_TLS_DIR, fallback);
}

function isFile(p: string): boolean {
  return fs.existsSync(p) && fs.statSync(p).isFile();
}

/** The effective mode: TLS_MODE, or auto-detect from the CA file. */
export function tlsMode(): TlsMode {
  const mode = (process.env.TLS_MODE ?? "").trim().toLowerCase();
  if (!mode) return isFile(envPath("TLS_CA", "server.crt")) ? "tls" : "none";
  if (!(MODES as readonly string[]).includes(mode)) {
    console.error(`TLS_MODE=${JSON.stringify(mode)}: use one of ${MODES.join(", ")}`);
    process.exit(1);
  }
  return mode as TlsMode;
}

function read(name: string, fallback: string, mode: TlsMode): Buffer {
  const p = envPath(name, fallback);
  if (!isFile(p)) {
    console.error(`TLS_MODE=${mode}: ${name} file ${p} not found`);
    process.exit(1);
  }
  return fs.readFileSync(p);
}

/** Kept for callers that only need "is this a TLS run". */
export function tlsAvailableForClient(): boolean {
  return tlsMode() !== "none";
}

export function channelCredentials(): ChannelCredentials {
  const mode = tlsMode();
  if (mode === "none") return credentials.createInsecure();
  const ca = read("TLS_CA", "server.crt", mode);
  if (mode === "mtls") {
    return credentials.createSsl(
      ca,
      read("TLS_CLIENT_KEY", "client.key", mode),
      read("TLS_CLIENT_CERT", "client.crt", mode),
    );
  }
  return credentials.createSsl(ca);
}

export function transportLabel(): string {
  const mode = tlsMode();
  if (mode === "none") {
    return (process.env.TLS_MODE ?? "").trim()
      ? "plaintext (TLS_MODE=none)"
      : "plaintext (no CA found; TLS_MODE unset)";
  }
  return `${mode === "mtls" ? "mTLS" : "TLS"} (TLS_MODE=${mode}, CA ${envPath("TLS_CA", "server.crt")})`;
}
