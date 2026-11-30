import { setTimeout as sleep } from "node:timers/promises";
import {
  AssistantMessageEventStream,
  getBundledModel,
  streamSimple,
  type Context,
  type Model,
  type StreamOptions,
} from "@oh-my-pi/pi-ai";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

// OMP's own GitHub Copilot OAuth app. Registering any `oauth` on `github-copilot` replaces OMP's built-in
// login, so this one stores the same credential fields and existing `/login github-copilot` sessions keep working.
const CLIENT_ID = "Ov23li8tweQw6odWQebz";
const DEFAULT_API = "https://api.githubcopilot.com";
const API_VERSION = "2026-08-01";
// GitHub OAuth tokens from the device flow do not expire.
const NEVER = Date.now() + 10 * 365 * 24 * 60 * 60 * 1000;

interface Credentials {
  access: string;
  refresh: string;
  expires: number;
  apiEndpoint?: string;
  tokenBasedBilling?: boolean;
}

interface Key {
  token: string;
  apiEndpoint?: string;
}

interface Route {
  model: string;
  token: string;
  account: string;
  until: number;
}

type Json = Record<string, unknown>;

function isJson(value: unknown): value is Json {
  return typeof value === "object" && value !== null;
}

function str(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

// One pick per OMP session, like Copilot's own clients: reused until its token nears expiry,
// the session compacts, or the account changes.
const routes = new Map<string, Route>();

async function postForm(url: string, body: Record<string, string>): Promise<Json> {
  const res = await fetch(url, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams(body),
  });
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  const json: unknown = await res.json();
  if (!isJson(json)) throw new Error(`${url}: unexpected response`);
  return json;
}

async function login(callbacks: {
  onAuth?: (info: { url: string; instructions?: string }) => void;
  onProgress?: (message: string) => void;
  signal?: AbortSignal;
}): Promise<Credentials> {
  const device = await postForm("https://github.com/login/device/code", {
    client_id: CLIENT_ID,
    scope: "read:user",
  });
  const deviceCode = str(device.device_code);
  const verificationUri = str(device.verification_uri);
  const userCode = str(device.user_code);
  if (!deviceCode || !verificationUri || !userCode) throw new Error("GitHub device login: invalid response");
  callbacks.onAuth?.({ url: verificationUri, instructions: `Enter code: ${userCode}` });

  let interval = Number(device.interval ?? 5) * 1000;
  const deadline = Date.now() + Number(device.expires_in ?? 900) * 1000;
  let token: string | undefined;
  while (!token) {
    if (Date.now() > deadline) throw new Error("GitHub device login timed out");
    await sleep(interval, undefined, { signal: callbacks.signal });
    const poll = await postForm("https://github.com/login/oauth/access_token", {
      client_id: CLIENT_ID,
      device_code: deviceCode,
      grant_type: "urn:ietf:params:oauth:grant-type:device_code",
    });
    token = str(poll.access_token);
    if (token) break;
    if (poll.error === "slow_down") interval += 5000;
    else if (poll.error !== "authorization_pending") throw new Error(`GitHub device login failed: ${poll.error}`);
  }

  callbacks.onProgress?.("Looking up Copilot endpoint...");
  const user = await fetch("https://api.github.com/copilot_internal/user", {
    headers: { Accept: "application/json", Authorization: `token ${token}` },
  });
  if (!user.ok) throw new Error(`Copilot is not enabled for this account (HTTP ${user.status})`);
  const info: unknown = await user.json();
  const endpoints = isJson(info) && isJson(info.endpoints) ? info.endpoints : {};
  const quota = isJson(info) && isJson(info.quota_snapshots) ? info.quota_snapshots.premium_interactions : undefined;
  const billing = isJson(info) ? (info.token_based_billing ?? (isJson(quota) ? quota.token_based_billing : undefined)) : undefined;
  return {
    access: token,
    refresh: token,
    expires: NEVER,
    apiEndpoint: str(endpoints.api),
    ...(typeof billing === "boolean" ? { tokenBasedBilling: billing } : {}),
  };
}

// Same JSON key OMP's built-in Copilot login produces, so its transport finds the account's endpoint.
function getApiKey(credentials: Credentials): string {
  return JSON.stringify({
    token: credentials.access,
    apiEndpoint: credentials.apiEndpoint,
    tokenBasedBilling: credentials.tokenBasedBilling,
  });
}

function parseKey(apiKey: string | undefined): Key {
  const parsed: unknown = apiKey ? JSON.parse(apiKey) : undefined;
  const token = isJson(parsed) ? str(parsed.token) : undefined;
  if (!isJson(parsed) || !token) throw new Error("Not logged in. Run /login github-copilot.");
  return { token, apiEndpoint: str(parsed.apiEndpoint) };
}

function lastUserPrompt(context: Context) {
  const user = context.messages.findLast((m) => m.role === "user");
  const parts = typeof user?.content === "string" ? [{ type: "text", text: user.content }] : (user?.content ?? []);
  return {
    prompt: parts.flatMap((p) => ("text" in p ? [p.text] : [])).join("\n"),
    hasImage: parts.some((p) => p.type === "image"),
  };
}

async function route(key: Key, context: Context, signal?: AbortSignal): Promise<Route> {
  const { prompt, hasImage } = lastUserPrompt(context);
  const res = await fetch(`${key.apiEndpoint ?? DEFAULT_API}/auto`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${key.token}`,
      "Content-Type": "application/json",
      "X-GitHub-Api-Version": API_VERSION,
    },
    body: JSON.stringify({ prompt, ...(hasImage ? { has_image: true } : {}) }),
    signal,
  });
  if (!res.ok) throw new Error(`Copilot Auto routing failed: HTTP ${res.status} ${await res.text()}`);
  const pick: unknown = await res.json();
  const model = isJson(pick) && isJson(pick.selected_model) ? str(pick.selected_model.id) : undefined;
  const token = isJson(pick) ? str(pick.session_token) : undefined;
  const expiresAt = isJson(pick) && typeof pick.expires_at === "number" ? pick.expires_at : undefined;
  if (!model || !token || !expiresAt) throw new Error("Copilot Auto routing: unexpected response");
  // Route again before the session token can expire mid-request.
  return { model, token, account: key.token, until: expiresAt * 1000 - 5 * 60_000 };
}

function streamAuto(model: Model, context: Context, options?: StreamOptions) {
  const out = new AssistantMessageEventStream();
  void (async () => {
    const key = parseKey(options?.apiKey);
    const sessionId = options?.sessionId ?? "default";
    let current = routes.get(sessionId);
    if (!current || current.until <= Date.now() || current.account !== key.token) {
      current = await route(key, context, options?.signal);
      routes.set(sessionId, current);
    }
    // A model newer than this OMP build is served over Responses, which current Copilot GPT models use.
    const target = getBundledModel("github-copilot", current.model) ?? {
      ...model,
      provider: "github-copilot",
      id: current.model,
      name: current.model,
      api: "openai-responses",
      baseUrl: DEFAULT_API,
    };
    // The session token unlocks only the model it was issued for.
    const inner = streamSimple(target, context, {
      ...options,
      headers: { ...options?.headers, "Copilot-Session-Token": current.token },
    });
    for await (const event of inner) out.push(event);
    out.end(await inner.result());
  })().catch((error: unknown) => out.fail(error));
  return out;
}

export default function copilotStudentPlugin(pi: ExtensionAPI) {
  pi.setLabel("Copilot Student");

  // Static `models` are appended to the built-in Copilot catalog; the custom api routes only `auto` here.
  pi.registerProvider("github-copilot", {
    baseUrl: DEFAULT_API,
    api: "copilot-student-auto",
    oauth: {
      name: "GitHub Copilot",
      login,
      refreshToken: async (credentials: Credentials) => credentials,
      getApiKey,
    },
    models: [
      {
        id: "auto",
        name: "Copilot Auto",
        reasoning: true,
        input: ["text", "image"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        // The smallest window in the Auto pool (gpt-4.1), since any pool model may serve a session.
        contextWindow: 128_000,
        maxTokens: 16_384,
      },
    ],
    streamSimple: streamAuto,
  });

  // Compaction rewrites the prompt, so the next request routes again.
  pi.on("session_compact", () => routes.clear());
}
