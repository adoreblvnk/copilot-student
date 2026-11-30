import {
  AssistantMessageEventStream,
  getBundledModel,
  streamSimple,
  type Context,
  type Model,
  type StreamOptions,
} from "@oh-my-pi/pi-ai";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

const DEFAULT_API = "https://api.githubcopilot.com";

interface Credentials {
  access: string;
  apiEndpoint?: string;
  tokenBasedBilling?: boolean;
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
const routes = new Map<string | undefined, Route>();

function parseKey(apiKey: string | undefined) {
  const parsed: unknown = apiKey ? JSON.parse(apiKey) : undefined;
  if (!isJson(parsed) || typeof parsed.token !== "string") throw new Error("Not logged in. Run /login github-copilot.");
  return { token: parsed.token, apiEndpoint: str(parsed.apiEndpoint) };
}

async function route(key: { token: string; apiEndpoint?: string }, context: Context, signal?: AbortSignal): Promise<Route> {
  const user = context.messages.findLast((m) => m.role === "user");
  const parts = typeof user?.content === "string" ? [{ type: "text", text: user.content }] : (user?.content ?? []);
  const prompt = parts.flatMap((p) => ("text" in p ? [p.text] : [])).join("\n");
  const res = await fetch(`${key.apiEndpoint ?? DEFAULT_API}/auto`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${key.token}`,
      "Content-Type": "application/json",
      // Without it Copilot answers 404 "invalid apiVersion".
      "X-GitHub-Api-Version": "2026-08-01",
    },
    body: JSON.stringify({ prompt, ...(parts.some((p) => p.type === "image") ? { has_image: true } : {}) }),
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
    let current = routes.get(options?.sessionId);
    if (!current || current.until <= Date.now() || current.account !== key.token) {
      current = await route(key, context, options?.signal);
      routes.set(options?.sessionId, current);
    }
    // A model newer than this OMP build is served over Responses, which current Copilot GPT models use.
    const target = getBundledModel("github-copilot", current.model) ?? {
      ...model,
      id: current.model,
      api: "openai-responses",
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
  // Static `models` are appended to the built-in Copilot catalog; the custom api routes only `auto` here.
  // OMP requires `oauth` with them; `/login` still runs OMP's built-in Copilot login, which takes precedence.
  pi.registerProvider("github-copilot", {
    baseUrl: DEFAULT_API,
    api: "copilot-student-auto",
    oauth: {
      name: "GitHub Copilot",
      refreshToken: async (credentials: Credentials) => credentials,
      // Same JSON key OMP's built-in Copilot login produces, so its transport finds the account's endpoint.
      getApiKey: (credentials: Credentials) =>
        JSON.stringify({
          token: credentials.access,
          apiEndpoint: credentials.apiEndpoint,
          tokenBasedBilling: credentials.tokenBasedBilling,
        }),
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
