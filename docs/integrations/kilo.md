# Kilo Code integration

[`integrations/kilo/daedalus.js`](../../integrations/kilo/daedalus.js) is a Kilo Code plugin. It
copies the daedalus token limits and the feature flags of each model into the Kilo config in memory.
The [Kilo loader](https://github.com/Kilo-Org/kilo/blob/6f08110d4dcc36200c084a7b4134ec040cedfd61/packages/opencode/src/plugin/index.ts#L93-L136) calls the exported async function, then its returned `config` hook.

| Item | Value |
| --- | --- |
| Runs | In Kilo, on the returned `config` hook, for each provider block |
| Reads | `GET {baseURL}/models` of daedalus, and the key of the block, Kilo auth store, then `DAEDALUS_API_KEY` |
| Writes | Model fields in the Kilo config, in memory. The config file does not change |
| Fails | Open: a late or a failed read logs 1 line, and the Kilo config keeps its own values |

```mermaid
flowchart LR
  A[Kilo reads its config] --> B[Provider block with a daedalus baseURL]
  B --> C[GET /models]
  C --> D[Patch each model of the block]
  D --> E[limit.context from max_input_tokens, limit.output from context]
  D --> F[reasoning, tool_call, vision fields]
  D --> I[variants from supported_efforts]
  G[daedalus does not answer in 3 s] --> H[fail open, no change]
```

| Kilo model field | Value |
| --- | --- |
| `limit.context` | `max_input_tokens` |
| `limit.output` | same as `limit.context` |
| `tool_call` | `supports_function_calling` |
| `reasoning` | `supports_reasoning` |
| `modalities.input`, `attachment` | `["text", "image"]` and `true`, when `supports_vision` is `true` |
| `variants` | `{ reasoningEffort: <effort> }` for each `supported_efforts` entry; skipped when the config entry already has `variants` |

This plugin updates each provider with id `daedalus` or a `daedalus/` model using its
`baseURL`. API keys resolve in order:

1. `options.apiKey` of the provider
2. Kilo auth store key from custom provider setup
3. The `DAEDALUS_API_KEY` variable

## Install

Copy the file into the Kilo plugin folder, then restart Kilo.

cmd:

```cmd
mkdir "%USERPROFILE%\.config\kilo\plugin"
copy integrations\kilo\daedalus.js "%USERPROFILE%\.config\kilo\plugin\"
```

PowerShell:

```powershell
New-Item -ItemType Directory -Force "$HOME\.config\kilo\plugin"
Copy-Item integrations\kilo\daedalus.js "$HOME\.config\kilo\plugin\"
```

bash:

```bash
mkdir -p ~/.config/kilo/plugin
cp integrations/kilo/daedalus.js ~/.config/kilo/plugin/
```

Kilo shows no routed model for a custom provider. The **Requests** page and the log show the model that served the request.
