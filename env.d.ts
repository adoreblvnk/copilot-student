// Minimal shapes of the host modules OMP injects at load time; only what this plugin touches.
declare module "@oh-my-pi/pi-ai" {
  export type ContentPart = { type: "text"; text: string } | { type: "image" } | { type: string };
  export interface Message {
    role: string;
    content: string | ContentPart[];
  }
  export interface Context {
    messages: Message[];
  }
  export interface Model {
    id: string;
    name: string;
    provider: string;
    api: string;
    baseUrl: string;
  }
  export interface StreamOptions {
    apiKey?: string;
    sessionId?: string;
    signal?: AbortSignal;
    headers?: Record<string, string>;
  }
  export interface AssistantMessageEvent {
    type: string;
  }
  export class AssistantMessageEventStream implements AsyncIterable<AssistantMessageEvent> {
    push(event: AssistantMessageEvent): void;
    end(result?: unknown): void;
    fail(error: unknown): void;
    result(): Promise<unknown>;
    [Symbol.asyncIterator](): AsyncIterator<AssistantMessageEvent>;
  }
  export function getBundledModel(provider: string, id: string): Model | undefined;
  export function streamSimple(model: Model, context: Context, options?: StreamOptions): AssistantMessageEventStream;
}

declare module "@oh-my-pi/pi-coding-agent" {
  export interface ExtensionAPI {
    setLabel(label: string): void;
    registerProvider(name: string, config: Record<string, unknown>): void;
    on(event: string, handler: () => unknown): void;
  }
}
