---
name: openrouter-review
description: Review code or text using a dedicated-quota model ladder (Gemini free → OpenRouter :free → cheap paid), with per-provider RPM throttle and anti-hallucination quote verification. Use as automatic fallback when codex:rescue fails, or as standalone reviewer. After presenting findings, can implement fixes directly with Edit/Write. Works with git diffs and/or text files (notes, docs, .md).
---

## Cuándo usar este skill
- **Modo fallback (automático):** cuando `codex:rescue` falla, no responde o agota
  créditos. Correr DE INMEDIATO, sin preguntar nada al usuario (ver "Modo fallback").
- **Modo manual:** como revisor standalone de código o texto, o segunda opinión.

## Cómo funciona el script (contexto)

`~/.claude/scripts/openrouter_review.py` ya trae la robustez integrada — no hay
que orquestarla desde el skill:
- **Escalera multi-proveedor con cuota DEDICADA primero:** el orden es
  `agy:gemini-4-hydrogen-medium` → `gemini:gemini-3.7-flash` → `gemini:gemini-3.6-flash` →
  `:free` de OpenRouter → Claude (créditos del Max) → pagado barato.
  **`agy` (5-dic-2026):** Antigravity CLI local (`%LOCALAPPDATA%\agy\bin\agy.exe`, login de Google
  de Rodolfo = plan familiar AI Plus, cuota SEMANAL compartida con la familia; `agy usage` la
  muestra). Sin llave. Va por stdin en stream-json, cerrado con `--mode plan --sandbox` en una
  carpeta vacía (por default `-p` arranca con permiso "always-proceed" y herramientas de
  comandos/archivos). Ganó la prueba de bugs sembrados. En consenso cuenta como familia `gemini`,
  así que el 2º revisor sale de OpenRouter. Si falta el binario o se acaba la cuota, se salta solo.
  Gemini usa cuota TUYA (no la alberca `:free` compartida de OpenRouter,
  que da 429 masivo en horas pico sin importar tu saldo). Un id con prefijo
  `cerebras:`/`gemini:` va a su endpoint; sin prefijo = OpenRouter. Se saltan solos si
  falta su key en el entorno.
  Cerebras no forma parte de la escalera (retiró `gemma-4-31b` y lo que queda cuesta saldo
  sin validar como revisor); `CEREBRAS_API_KEY` no se usa aquí.
- **Throttle de RPM por proveedor** (`PROVIDER_MIN_INTERVAL`, estado en
  `openrouter_ratelimit.json`): respeta el rate limit gratis de cada proveedor ENTRE
  invocaciones (Cerebras 5 req/min → 12s; Gemini ~15 rpm → 4.5s). "No me cobren":
  quedarse dentro del free tier. Best-effort (no atómico entre procesos paralelos).
- La parte `:free` de OpenRouter sigue AUTO-REFRESCADA desde /api/v1/models (cache
  semanal, heurística por familia-de-código + contexto); `FREE_MODELS` queda como
  semilla. Retry+backoff inteligente en 429/5xx: respeta `Retry-After` si es corto,
  si no salta de modelo (los :free suelen tener tope diario, esperar no los desatura).
- **Inputs enormes (diffs de cientos de líneas):** truncan la salida de cualquier
  modelo y rompen el JSON. El script lo detecta (`finish_reason=length` / `MAX_TOKENS`)
  y **salta de modelo SIN cuarentenar** (no castiga a gemma/gemini por un diff gigante).
  Aun así, para un review muy grande conviene **`--model auto`** (un solo modelo) en vez
  de `consensus`, o **trocear el input**: el consensus con input enorme puede tardar o
  escalar a los `:free` saturados y colgarse.
- **Salida en `:free`:** son modelos de razonamiento y su pensamiento cuenta contra
  `max_tokens`. OpenRouter recibe `MAX_OUT_TOKENS=30000` y `rank_free_models` excluye los
  `:free` con `top_provider.max_completion_tokens` < `MIN_COMPLETION` (30000); Gemini usa
  8000. Semilla `FREE_MODELS`: nemotron-3.5-super-vl, nemotron-3-ultra, qwen3.8-27b,
  nemotron-3.5-lightning, gemma-4-31b. `MEASURED_FIRST` (6-dic-2026) pone primero los `:free`
  validados con bugs sembrados aunque la heurística los excluya: hoy super-vl (3/3, ~60 s), que
  es el 2º revisor del consenso detrás de agy. Un texto de ~36 KB en `--model free` responde en ~11 s.
- Si todos los gratis fallan, entra **Claude con los créditos de API del Max 5x** (100 USD/mes que
  vencen cada ciclo): `anthropic:claude-sonnet-5-5` → `anthropic:claude-haiku-5-5`. Va después de
  los gratis a propósito: Claude no debe ser el primer revisor de código que escribe Claude. Key:
  env `CLAUDE_CREDITS_API_KEY` o sección «Anthropic Console» de `api_keys_proyectos.md` — NUNCA
  `ANTHROPIC_API_KEY` (Claude Code cobraría a la API en vez de la suscripción). Sin key, se omite.
- Si Claude también falla, cae solo al pagado más barato decente
  (deepseek-v4-flash, ~$0.10/M in — un review típico cuesta centavos) y lo avisa
  en stderr con `AVISO: se uso modelo PAGADO`.
- Anti-alucinación: exige JSON con cita textual por finding y descarta
  automáticamente todo finding cuya cita no exista en el input (lo reporta en stderr).
- `--model consensus`: dos modelos distintos; findings `confirmado x2` vs
  `1 modelo (baja confianza)`.

## Pasos

### 1. Verificar API keys

```bash
echo "OR=${OPENROUTER_API_KEY:+ok} GM=${GEMINI_API_KEY:+ok}"
```

- `OPENROUTER_API_KEY` es **requerida** (catálogo `:free` + fallback pagado). Si falta:
  "Falta `OPENROUTER_API_KEY`. Debería estar en settings.json — reinicia Claude Code."
  Y detener.
- `GEMINI_API_KEY` es **recomendada** (peldaños con cuota dedicada). Si falta, el script se
  degrada solo a la escalera OpenRouter y lo avisa en stderr (`omito gemini:…`) — funciona,
  solo pierde velocidad y la cuota propia. Ambas viven en `settings.json` bajo `env`.

### 2. Determinar el modo de invocación

**Modo fallback** (vienes de un codex:rescue fallido o el flujo de code review
te mandó aquí): NO preguntar nada. Usar `--model consensus` directo y saltar al paso 3.

**Modo manual** (el usuario invocó el skill directamente): preguntar con
AskUserQuestion:
- **Consensus — 2 modelos gratis (Recomendado)** — dos revisores independientes,
  findings etiquetados por confianza. Gratis salvo que los gratis fallen.
- **Auto — 1 modelo** — más rápido, escalera gratis con fallback a pagado barato.
- **Free — solo gratis** — nunca paga; si todos dan 429, falla y reporta.
- **Paid — directo al pagado** — Claude (créditos del Max) y luego deepseek-v4-flash (~$0.10/M in, $0.20/M out), sin esperas.

Mapear a `--model consensus|auto|free|paid`.

### 3. Recopilar input

Ejecutar en paralelo:
```bash
git diff HEAD 2>/dev/null || true
git diff --cached 2>/dev/null || true
```

Leer también cualquier archivo que el usuario (o el flujo de fallback) haya
especificado. Si no hay diff ni archivos: preguntar "¿Qué quieres revisar?"
y esperar (solo en modo manual; en fallback, usar los archivos que venían
del intento de codex:rescue).

### 4. Construir el prompt

Escribir a un archivo **propio de esta corrida**, nunca a uno fijo: varias sesiones de Claude corren a la vez
y un nombre compartido hace que una revisión analice el texto de otra sin aviso (pasó el 5-dic-2026).
Crear la ruta así y usar la MISMA variable en el paso 5:

```bash
PF=$(mktemp "$HOME/.claude/scripts/.or_review_prompt.XXXXXX")
```

y escribir el prompt en `$PF`:

```
=== CONTEXTO PARA REVIEW ===

[Solo si hay diff]
--- GIT DIFF ---
<contenido del diff>

[Solo si hay archivos]
--- ARCHIVOS ---
<nombre de archivo>:
<contenido del archivo>

[Si vienes de codex:rescue, incluir también los invariantes del dominio que
se le habían pasado a codex]
--- INVARIANTES DEL DOMINIO ---
<invariantes>
```

No hace falta añadir instrucciones de review al prompt — el system prompt del
script ya las trae (incluido el formato JSON con citas).

### 5. Ejecutar el script

```bash
PYTHON_BIN=$(command -v python 2>/dev/null || command -v python3 2>/dev/null || echo "$HOME/AppData/Local/Programs/Python/Python312/python.exe")
"$PYTHON_BIN" "$HOME/.claude/scripts/openrouter_review.py" \
  --prompt-file "$PF" \
  --mode review \
  --model <según paso 2>
```

Al terminar, borrar el archivo (`rm -f "$PF"`). Antes de usar el resultado, confirmar que los hallazgos
citan archivos de ESTA tarea. Leer stderr: ahí van los saltos de escalera, findings descartados por cita no
verificable, y el aviso si se usó modelo pagado. Resumir eso al usuario en una
línea (ej. "gemini-3.7-flash dio 429, revisó gemini-3.6-flash, 1 finding
descartado por cita inventada, costo $0").

### 6. Presentar findings

El stdout ya viene estructurado (severidad, cita, problema, fix, confianza).
Presentarlo tal cual o condensado. Reglas:
- Findings `confirmado x2` → alta credibilidad.
- Findings `baja confianza` → presentarlos como tales; verificar contra el
  archivo real antes de actuar sobre ellos.
- Si el script descartó findings (stderr), mencionarlo: es la señal de que el
  filtro anti-alucinación está trabajando.

### 7. Aplicar fixes

- **Severidad alta** (bug, seguridad, dato incorrecto) y `confirmado x2`:
  aplicar autónomamente con Edit/Write (regla de CLAUDE.md global).
- **Alta pero baja confianza:** verificar contra el archivo real; si se
  confirma, aplicar; si no, descartar y decirlo.
- **Media/baja:** listar y preguntar (en modo manual) o solo listar (en fallback).

Fixes independientes en paralelo; dependientes en secuencia. Al final,
reportar qué cambió y qué quedó pendiente.

## Mantenimiento

La escalera GRATIS se auto-refresca: `load_free_models()` consulta
`https://openrouter.ai/api/v1/models` y cachea una semana en
`openrouter_models_cache.json` (junto al script). `FREE_MODELS` es solo semilla/fallback
si la consulta falla. Para
forzar un refresco antes de la semana: borrar ese cache.

`PAID_MODELS` sigue hardcoded (precios verificados 2026-09-30: deepseek-v4-flash $0.079/$0.157 por M, qwen3-235b-a22b-2507 $0.0875/$0.35); revisar solo si el
pagado de respaldo cambia de precio.
