#!/usr/bin/env python3
"""Revisor de codigo/texto via OpenRouter.

Endurecido 2026-06-10:
- Escalera de modelos GRATIS verificados contra /api/v1/models (no router generico).
- Retry con backoff en 429/5xx antes de saltar al siguiente modelo.
- Fallback automatico al pagado mas barato decente (deepseek-v4-flash).
- Anti-alucinacion: salida JSON con cita textual obligatoria; toda cita se
  verifica contra el input y los findings no verificables se descartan.
- Modo consensus: dos modelos distintos; findings "confirmado x2" vs "baja confianza".

Actualizado 2026-06-19:
- Escalera GRATIS auto-refrescada desde /api/v1/models (cache semanal); la lista
  clavada a mano (FREE_MODELS) queda como semilla y red de seguridad si la consulta falla.
- 429 mas inteligente: respeta Retry-After si es corto, si no salta de modelo de
  inmediato (los :free suelen tener tope DIARIO; esperar 8s no los desatura).
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# Verificado contra https://openrouter.ai/api/v1/models el 2026-06-19.
# Si un modelo desaparece del catalogo, la escalera salta al siguiente.
# Orden: especialista de codigo y MoE agiles primero (en MoE manda la velocidad los params
# ACTIVOS, no el total); densos lentos abajo o fuera.
# ACTUALIZADO 2026-09-30: qwen3-coder:free y gpt-oss-120b:free ya no estan en el catalogo;
# semilla = :free vivos con salida maxima >= MIN_COMPLETION (verificado contra /api/v1/models).
FREE_MODELS = [
    "nvidia/nemotron-3.5-super-vl:free",        # medido 6-dic-2026: 3/3 bugs, ~60 s; ctx 1M, salida 131K
    "nvidia/nemotron-3-ultra-550b-a55b:free",   # 550B MoE (55B act), ctx 1M, salida max 65K
    "qwen/qwen3.8-27b:free",                    # 27B, ctx 262K, salida max 235K
    "nvidia/nemotron-3.5-lightning:free",       # ctx 1M, salida max 65K
    "google/gemma-4-31b-it:free",               # ctx 262K, salida max 32K
]
# Medidos con bugs sembrados (6-dic-2026, bench de NVIDIA): van PRIMERO en la escalera gratis
# si estan en el catalogo, aunque la heuristica los excluya o los ponga abajo. super-vl cae en
# el marcador "-vl" y pesa menos que ultra, pero acierta igual (3/3 y el bug escondido) y
# tarda ~60 s contra ~80 s de ultra.
MEASURED_FIRST = ["nvidia/nemotron-3.5-super-vl:free"]
PAID_MODELS = [
    "deepseek/deepseek-v4-flash",   # $0.079/M in, $0.157/M out (2026-09-30), 1M ctx, salida max 384K
    "qwen/qwen3-235b-a22b-2507",    # $0.0875/M in, $0.35/M out (2026-09-30), 262K ctx
]
API_URL = "https://openrouter.ai/api/v1/chat/completions"
RETRIES_PER_MODEL = 2
BACKOFF_SECONDS = 8
MIN_QUOTE_LEN = 8  # citas mas cortas no identifican nada y "verifican" por accidente

# --- Proveedores con cuota DEDICADA (2026-07-04) ------------------------------
# Los :free de OpenRouter son una alberca COMPARTIDA con todo el planeta: en horas pico
# dan 429 sin importar tu saldo. La solucion no es reordenar esa alberca sino anteponerle
# proveedores con cuota TUYA. Verificados como revisores 2026-07-04 (5/5 bugs sembrados,
# 0 falsos positivos, respetan foco en test adversarial): gemma-4-31b ~0.7s, gemini-flash
# ~8s. Un modelo con prefijo 'cerebras:'/'gemini:' va a su endpoint; sin prefijo = OpenRouter.
CEREBRAS_URL = "https://api.cerebras.ai/v1/chat/completions"
GEMINI_URL_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Escalera: primero cuota dedicada rapida (gemma), luego gemini, luego la alberca :free de
# OpenRouter, y al final el pagado barato (PAID_MODELS). Orden pedido por Rodolfo 2026-07-04.
# Gemini va PINNEADO, no por alias: el 2026-08-16 `gemini-flash-latest` devolvía 503
# "experiencing high demand" de forma sistemática (tumbó este mismo peldaño dos veces en
# un review real) mientras los modelos con versión explícita respondían en 1-3 s con la
# misma key. El alias reparte contra un pool compartido y saturado. Se listan dos pines:
# ningún modelo de Google es inmune por sí solo, la redundancia es lo que sostiene.
# 2026-09-13: se quitó `cerebras:gemma-4-31b`. Cerebras retiró el modelo (404 model_not_found desde
# el 10-sep) y lo que queda allá (qwen-3.8-27b) gasta saldo prepagado y no está validado como revisor.
# Decisión de Rodolfo: escalera gratis. El soporte `cerebras:` se deja en resolve_provider por si vuelve.
# 2026-12-05: `agy:` (Antigravity CLI con la cuenta de Google del usuario, cuota SEMANAL de
# Google AI Plus) va PRIMERO. Ganó la prueba de bugs sembrados (3/3 x3 y el bug sin pista 2/2)
# con respuestas limpias. No usa llave: corre el binario local. Si no está instalado o la cuota
# se acabó, la escalera sigue a la API de Gemini como antes.
DEDICATED_FREE = ["agy:gemini-4-hydrogen-medium", "gemini:gemini-3.7-flash", "gemini:gemini-3.6-flash"]
AGY_EXE = (os.environ.get("AGY_EXE") or shutil.which("agy")
           or os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe"))
AGY_TIMEOUT_S = 300
# RPM: intervalo minimo entre llamadas al MISMO proveedor gratis, respetado ENTRE
# invocaciones via archivo de estado. Cerebras free = 5 req/min -> 12s; Gemini flash free
# ~15 rpm -> 4.5s con margen. "No me cobren" (Rodolfo): quedarse dentro del free tier.
PROVIDER_MIN_INTERVAL = {"cerebras": 12.0, "gemini": 4.5}

# --- Claude con los creditos de API del Max 5x (2026-10-18) -------------------
# 100 USD/mes que vencen cada ciclo: van ANTES del pagado de OpenRouter (lo reemplazan) pero
# DESPUES de gemini y los :free, para que el primer revisor siga siendo de otra familia que
# el autor del codigo (Claude). La key NO vive en el entorno: una ANTHROPIC_API_KEY en Windows
# haria que Claude Code cobre a la API en vez de la suscripcion (regla de Rodolfo). Se lee de
# CLAUDE_CREDITS_API_KEY si existe, si no de la seccion "Anthropic Console" del archivo de llaves.
CLAUDE_CREDITS = ["anthropic:claude-sonnet-5-5", "anthropic:claude-haiku-5-5"]
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_KEYS_FILE = os.path.join(os.path.expanduser("~"), ".claude", "projects",
                                   "C--Users-chido", "memory", "api_keys_proyectos.md")
RATELIMIT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "openrouter_ratelimit.json")

# --- Auto-refresco de la escalera GRATIS (2026-06-19) -------------------------
# El catalogo de OpenRouter cambia: los :free aparecen y desaparecen (la v1 murio
# porque deepseek-r1:free se borro). En vez de confiar solo en FREE_MODELS clavado
# arriba, se consulta /api/v1/models y se cachea una semana. FREE_MODELS sigue como
# semilla y red de seguridad si la consulta falla. Cero IA: la seleccion es heuristica.
MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "openrouter_models_cache.json")
CACHE_TTL_SECONDS = 7 * 24 * 3600
# Cuarentena: un modelo que se porta mal (JSON basura, HTTP 4xx) se saca de la escalera por
# un cooldown y se registra en el log. Se reintenta solo cuando expira (auto-sanacion). Los
# 429 (rate limit) NO mandan a cuarentena: el modelo esta bien, solo lleno hoy.
QUARANTINE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "openrouter_quarantine.json")
QUARANTINE_COOLDOWN_SECONDS = 24 * 3600       # HTTP 4xx: modelo roto/dado de baja, fuera 1 dia
QUARANTINE_SOFT_COOLDOWN_SECONDS = 2 * 3600   # JSON malo: suele ser transitorio (truncamiento
                                              # por max_tokens, mala suerte), fuera solo un rato
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "openrouter_review.log")
# 2026-09-30: los :free son modelos de RAZONAMIENTO y el pensamiento cuenta contra max_tokens.
# Con 8000 fijos, un input de ~40 KB agotaba el tope pensando (finish_reason=length) y el JSON
# nunca salia. Se sube el tope y se exige a los :free una salida maxima que lo soporte (si no,
# OpenRouter rechazaria con 400 y el modelo caeria en cuarentena injustamente).
MAX_OUT_TOKENS = 30000       # tope de salida pedido a OpenRouter
MIN_COMPLETION = 30000       # un :free con top_provider.max_completion_tokens menor se excluye
MIN_CONTEXT = 32000          # un revisor con < 32K de contexto no sirve para diffs reales
MAX_FREE_LADDER = 10         # cuantos modelos gratis conservar en la escalera
RETRY_AFTER_MAX = 30         # si el 429 pide esperar mas que esto, saltar de modelo
SMALL_PARAMS_B = 50          # < esto = "modelito": va al fondo, no compite con los grandes
DENSE_SLOW_B = 150           # un modelo DENSO (sin params activos declarados) >= esto es muy
                             # lento en el tier gratis y se excluye (ej. hermes-405B denso)
# Familias conocidas-buenas-para-codigo (porton: solo estas entran a la escalera). El orden
# prioriza al especialista de codigo y a los modelos agiles; la familia ya ordena
# coder > gpt-oss > nemotron > ... Sin un LLM evaluando "para que sirve cada uno".
PREFERRED_FAMILIES = ["coder", "deepseek", "gpt-oss", "nemotron", "qwen3", "qwen",
                      "llama", "mistral", "gemma"]
# Modelos que pasan el filtro de familia por coincidencia de substring pero NO son
# revisores de codigo (moderacion, vision-only, audio/musica, embeddings): se excluyen.
EXCLUDE_MARKERS = ["content-safety", "guardrail", "moderation", "uncensored", "venice",
                   "lyria", "whisper", "embed", "rerank", "-tts", "-vl", "-omni"]

JSON_RULES = (
    'Responde UNICAMENTE con JSON valido (sin markdown, sin texto fuera del JSON) con esta forma: '
    '{"findings": [{"severity": "alta|media|baja", '
    '"location": "archivo y linea o seccion", '
    '"quote": "fragmento TEXTUAL copiado caracter por caracter del contenido revisado", '
    '"problem": "descripcion concreta del problema", '
    '"fix": "fix especifico sugerido"}]} '
    "REGLAS DURAS: quote DEBE ser copia exacta de un fragmento del input (maximo 200 caracteres). "
    "Si no puedes citar el fragmento exacto, NO reportes ese finding. "
    "No inventes archivos, lineas, funciones ni codigo que no aparezca en el input. "
    'Si no hay problemas reales, responde {"findings": []}. No rellenes por compromiso.'
)

SYSTEM_PROMPTS = {
    "review": (
        "Eres un revisor experto de codigo y texto. Analiza el contenido y reporta: "
        "(1) bugs o errores logicos, (2) problemas de seguridad, "
        "(3) mejoras de claridad o estructura. " + JSON_RULES
    ),
    "rescue": (
        "Eres un ingeniero senior. Para cada problema encontrado propone el fix exacto "
        "listo para aplicar. " + JSON_RULES
    ),
}


def log(msg):
    print(f"[openrouter-review] {msg}", file=sys.stderr)


class TruncatedResponse(RuntimeError):
    """La salida se corto por tope de tokens (input muy grande), no por modelo roto. Se salta
    de modelo SIN cuarentena: castigar 2h a gemma/gemini por un diff enorme seria injusto."""


def resolve_provider(model_id):
    """(provider, api_id, key_env) de un id de la escalera. Prefijo 'cerebras:'/'gemini:'
    -> ese proveedor con su api_id limpio; sin prefijo = OpenRouter (comportamiento
    historico intacto). No toca red: puro parseo del id."""
    if model_id.startswith("cerebras:"):
        return "cerebras", model_id.split(":", 1)[1], "CEREBRAS_API_KEY"
    if model_id.startswith("gemini:"):
        return "gemini", model_id.split(":", 1)[1], "GEMINI_API_KEY"
    if model_id.startswith("anthropic:"):
        return "anthropic", model_id.split(":", 1)[1], "CLAUDE_CREDITS_API_KEY"
    if model_id.startswith("agy:"):
        return "agy", model_id.split(":", 1)[1], None   # CLI local con login de Google, sin llave
    return "openrouter", model_id, "OPENROUTER_API_KEY"


def agy_disponible():
    return bool(AGY_EXE) and os.path.isfile(AGY_EXE)


def _call_agy(prompt, model, mode):
    """Antigravity CLI en modo sin interfaz. El texto va por stdin en stream-json (por argv
    Windows topa en ~32K caracteres). Va cerrado: --mode plan + --sandbox y en una carpeta vacía,
    porque por default el modo -p arranca con permiso 'always-proceed' y trae herramientas para
    correr comandos y escribir archivos. Cuota agotada o cualquier error -> excepción, y la
    escalera salta al siguiente peldaño."""
    msg = json.dumps({"event": "user",
                      "message": {"content": SYSTEM_PROMPTS[mode] + "\n\n" + prompt}})
    with tempfile.TemporaryDirectory(prefix="agy_review_") as vacio:
        r = subprocess.run(
            [AGY_EXE, "--input-format", "stream-json", "--output-format", "stream-json",
             "--mode", "plan", "--sandbox", "--model", model, "-p="],
            input=msg + "\n", capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=AGY_TIMEOUT_S, cwd=vacio)
    result = None
    for linea in r.stdout.splitlines():
        try:
            ev = json.loads(linea)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "result":
            result = ev.get("result") or {}
    if not result:
        raise RuntimeError(f"agy sin resultado (exit {r.returncode}): {r.stderr.strip()[-200:]}")
    if result.get("status") != "SUCCESS":
        raise RuntimeError(f"agy: {result.get('error') or result.get('finished_reason') or 'error'}")
    content = result.get("response") or ""
    if not content.strip():
        raise RuntimeError("respuesta vacia")
    return content


def anthropic_key(path=ANTHROPIC_KEYS_FILE):
    """Key de los creditos de API: env CLAUDE_CREDITS_API_KEY o, si no, la primera `sk-ant-...`
    bajo el encabezado '## Anthropic Console' del archivo de llaves. None si no hay."""
    key = os.environ.get("CLAUDE_CREDITS_API_KEY")
    if key:
        return key
    try:
        with open(path, encoding="utf-8") as fh:
            texto = fh.read()
    except OSError:
        return None
    seccion = re.search(r"^## Anthropic Console.*?(?=^## |\Z)", texto, re.S | re.M)
    m = seccion and re.search(r"sk-ant-[A-Za-z0-9_-]{20,}", seccion.group(0))
    return m.group(0) if m else None


def _throttle(provider):
    """Respeta el RPM del proveedor ENTRE invocaciones: si su ultima llamada fue hace menos
    que PROVIDER_MIN_INTERVAL, duerme la diferencia. Estado compartido en archivo (escritura
    atomica). OpenRouter no throttlea (cuenta pagada holgada; su 429 se maneja saltando de
    modelo). Ante archivo corrupto: no espera (en el peor caso, una llamada de mas).

    BEST-EFFORT, no atomico entre procesos concurrentes: el ciclo leer->calcular->escribir no
    esta bloqueado, asi que dos reviews en paralelo pueden no espaciarse esa ronda. Suficiente
    para uso secuencial (el caso real); en Developer tier de Cerebras el peor caso es micro-costo,
    no baneo, y un 429 del free tier se maneja saltando de modelo. Si algun dia se corren muchos
    reviews en paralelo, hara falta un file lock (fcntl/msvcrt) — hoy seria sobre-ingenieria."""
    interval = PROVIDER_MIN_INTERVAL.get(provider)
    if not interval:
        return
    try:
        with open(RATELIMIT_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
        state = state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        state = {}
    last = state.get(provider, 0)
    wait = interval - (time.time() - last) if isinstance(last, (int, float)) else 0
    if wait > 0:
        log(f"throttle {provider}: espero {wait:.1f}s para respetar su RPM")
        time.sleep(wait)
    state[provider] = time.time()
    try:
        tmp = RATELIMIT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, RATELIMIT_PATH)
    except OSError as exc:
        log(f"no se pudo escribir el estado de rate-limit ({exc})")


def call_model(prompt, model, mode):
    """Despacha la llamada al proveedor que corresponda al id del modelo. La key se lee del
    entorno (nunca se hardcodea: este script es publico). Respeta el RPM del proveedor."""
    provider, api_id, key_env = resolve_provider(model)
    if provider == "agy":
        return _call_agy(prompt, api_id, mode)
    key = anthropic_key() if provider == "anthropic" else os.environ.get(key_env)
    if not key:
        donde = "entorno ni archivo de llaves" if provider == "anthropic" else "entorno"
        raise RuntimeError(f"falta {key_env} ({donde}) para {model}")
    _throttle(provider)
    if provider == "gemini":
        return _call_gemini(prompt, api_id, mode, key)
    if provider == "anthropic":
        return _call_anthropic(prompt, api_id, mode, key)
    url = CEREBRAS_URL if provider == "cerebras" else API_URL
    # Cerebras esta detras de Cloudflare y banea el User-Agent de urllib con 403 code 1010.
    extra = {"User-Agent": "Mozilla/5.0"} if provider == "cerebras" else None
    return _call_openai_compat(prompt, api_id, mode, key, url, extra,
                               max_tokens=MAX_OUT_TOKENS if provider == "openrouter" else 8000)


def _call_openai_compat(prompt, model, mode, api_key, url, extra_headers=None, max_tokens=8000):
    """Endpoint estilo OpenAI /chat/completions (OpenRouter y Cerebras). Un modelo de
    razonamiento deja content vacio y todo en 'reasoning'; se toma content y si no, reasoning."""
    payload = json.dumps({
        "model": model,
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPTS[mode]},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"API devolvio error: {data['error']}")
    try:
        choice = data["choices"][0]
        msg = choice["message"]
        content = msg.get("content") or msg.get("reasoning")
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        # AttributeError: si 'message' viene null, msg.get() reventaria fuera del except.
        raise RuntimeError(f"Respuesta inesperada del endpoint: {data}") from e
    if choice.get("finish_reason") == "length":
        raise TruncatedResponse(f"{model}: salida truncada por max_tokens (input muy grande)")
    if not content or not content.strip():
        raise RuntimeError("respuesta vacia")
    return content


def _call_anthropic(prompt, model, mode, api_key):
    """Messages API de Anthropic, stdlib. Sin temperature: Sonnet/Haiku 5.5 dan 400 con valores
    no default. El thinking adaptativo viene encendido; se toman solo los bloques 'text'."""
    payload = json.dumps({
        "model": model,
        "max_tokens": 16000,
        "system": SYSTEM_PROMPTS[mode],
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    req = urllib.request.Request(ANTHROPIC_URL, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    stop = data.get("stop_reason")
    if stop == "max_tokens":
        raise TruncatedResponse(f"{model}: salida truncada por max_tokens (input muy grande)")
    if stop == "refusal":
        raise RuntimeError(f"{model}: rechazo ({data.get('stop_details')})")
    content = "".join(b.get("text", "") for b in data.get("content") or []
                      if isinstance(b, dict) and b.get("type") == "text")
    if not content.strip():
        raise RuntimeError("respuesta vacia")
    return content


GEMINI_HOST = "generativelanguage.googleapis.com"
# Hosts de Google que comparten frontend con la API de Gemini; si su IP responde, sirve de desvio.
GEMINI_ALT_HOSTS = ("oauth2.googleapis.com", "aiplatform.googleapis.com")
_gemini_ruta_lista = False
_gemini_sin_ruta = False          # True si ni el host ni las IPs alternas responden: saltar Gemini
GEMINI_PRUEBA_TOPE_S = 10         # tope total para la prueba de ruta (review de Codex, 30-sep-2026)


def _tcp_ok(ip, timeout=3):
    try:
        with socket.create_connection((ip, 443), timeout=timeout):
            return True
    except OSError:
        return False


def _asegurar_ruta_gemini():
    """Desde la red de la casa, el bloque de IPs de Google al que resuelve la API de Gemini
    (172.217.112-119.x) da timeout de conexion (diagnostico 30-sep-2026; ver memoria
    feedback_gemini_red_bloqueo). Si el host no responde en 3 s, se busca una IP de Google que
    si responda y se desvia SOLO ese host con getaddrinfo: SNI y certificado siguen usando el
    nombre original, asi que TLS se verifica igual. Una vez por proceso."""
    global _gemini_ruta_lista, _gemini_sin_ruta
    if _gemini_ruta_lista:
        return
    _gemini_ruta_lista = True
    limite = time.monotonic() + GEMINI_PRUEBA_TOPE_S
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(GEMINI_HOST, 443, socket.AF_INET)}
    except OSError:
        ips = set()
    if any(_tcp_ok(ip) for ip in sorted(ips)[:2]):
        return
    for alt in GEMINI_ALT_HOSTS:
        try:
            cand = [a[4][0] for a in socket.getaddrinfo(alt, 443, socket.AF_INET)][:2]
        except OSError:
            continue
        for ip in cand:
            if time.monotonic() > limite:
                break
            if ip not in ips and _tcp_ok(ip):
                original = socket.getaddrinfo

                def _gai(host, *args, _ip=ip, _orig=original, **kw):
                    return _orig(_ip if host == GEMINI_HOST else host, *args, **kw)

                socket.getaddrinfo = _gai
                print(f"[openrouter-review] {GEMINI_HOST} no responde desde esta red; "
                      f"desvio via {ip} (IP de {alt})", file=sys.stderr)
                return
    _gemini_sin_ruta = True
    print(f"[openrouter-review] {GEMINI_HOST} no responde y no hay IP alterna; salto Gemini",
          file=sys.stderr)


def _call_gemini(prompt, model, mode, api_key):
    """Endpoint NATIVO de Gemini (generateContent). El OpenAI-compat de Google esta roto
    (503/truncado, verificado); el nativo funciona con urllib. La key va en query string.
    responseMimeType JSON fuerza salida parseable."""
    _asegurar_ruta_gemini()
    if _gemini_sin_ruta:
        raise RuntimeError(f"{GEMINI_HOST} sin ruta desde esta red")
    url = GEMINI_URL_TMPL.format(model=model) + f"?key={api_key}"
    payload = json.dumps({
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPTS[mode]}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 30000,
                             "responseMimeType": "application/json"},
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    try:
        cand = data["candidates"][0]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"Respuesta inesperada de Gemini: {data}") from e
    fr = cand.get("finishReason")
    if fr == "MAX_TOKENS":
        raise TruncatedResponse("gemini: salida truncada por maxOutputTokens (input muy grande)")
    if fr not in (None, "STOP"):
        raise RuntimeError(f"Gemini corto la respuesta (finishReason={fr})")
    # 'content' puede venir null (bloqueo de seguridad sin finishReason): or {} evita AttributeError.
    parts = (cand.get("content") or {}).get("parts", [])
    content = "".join(p.get("text", "") for p in parts)
    if not content.strip():
        raise RuntimeError("respuesta vacia")
    return content


def _is_zero(x):
    try:
        return float(x) == 0.0
    except (TypeError, ValueError):
        return False


def _http_get_json(url, api_key, timeout=30):
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {api_key}"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _params_b(model):
    """Params TOTALES en miles de millones, inferidos del id y el name (ej. '...-550b-a55b'
    -> 550, 'Qwen3 Coder 480B' -> 480). El \\b inicial evita capturar los params ACTIVOS
    ('a55b': la 'a' pega al numero, no hay frontera de palabra, asi que '55b' NO matchea).
    Toma el mayor de los totales. 0.0 si no se detecta. Sin red ni LLM: puro parseo."""
    text = ((model.get("id") or "") + " " + (model.get("name") or "")).lower()
    return max((float(n) for n in re.findall(r"\b(\d+(?:\.\d+)?)\s*b\b", text)), default=0.0)


def _active_b(model):
    """Params ACTIVOS declarados (patron 'aNNb', ej. 'a35b' -> 35) en id/name; None si no
    los declara. En un MoE los activos mandan la velocidad; un modelo sin 'aNNb' se trata
    como DENSO (enciende todos sus params -> lento si es grande)."""
    text = ((model.get("id") or "") + " " + (model.get("name") or "")).lower()
    vals = [float(n) for n in re.findall(r"a(\d+(?:\.\d+)?)\s*b\b", text)]
    return max(vals) if vals else None


def rank_free_models(catalog):
    """Del catalogo de /api/v1/models, los ids GRATIS utiles para revisar codigo, ordenados.
    Funcion PURA (no toca red): recibe el dict ya parseado y aplica la heuristica.

    Orden buscado: especialista de codigo y modelos agiles primero; modelitos al fondo;
    gigantes DENSOS (lentos) fuera. Concretamente:
      - Gratis (id ':free' o pricing prompt+completion == 0) con contexto >= MIN_CONTEXT.
      - Excluye no-revisores (EXCLUDE_MARKERS) y familias desconocidas.
      - Excluye densos gigantes: sin 'aNNb' declarado y total >= DENSE_SLOW_B (ej. hermes-405B
        denso, que enciende sus 405B completos -> lentisimo en el tier gratis).
      - Ordena por (modelo serio antes que modelito, familia preferida, mayor tamano, mayor
        contexto). El porton de familia ya prioriza coder > gpt-oss > nemotron > ...
      Tope MAX_FREE_LADDER."""
    data = catalog.get("data") if isinstance(catalog, dict) else None
    if not isinstance(data, list):
        return []
    cands = []
    for m in data:
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or ""
        low = mid.lower()
        full = (mid + " " + (m.get("name") or "")).lower()
        pricing = m.get("pricing") or {}
        es_gratis = mid.endswith(":free") or (
            _is_zero(pricing.get("prompt")) and _is_zero(pricing.get("completion")))
        if not es_gratis:
            continue
        try:
            ctx = int(m.get("context_length") or 0)
        except (TypeError, ValueError):
            ctx = 0
        if ctx < MIN_CONTEXT:
            continue
        if any(marker in full for marker in EXCLUDE_MARKERS):
            continue
        try:
            maxc = int((m.get("top_provider") or {}).get("max_completion_tokens") or 0)
        except (TypeError, ValueError):
            maxc = 0
        if maxc and maxc < MIN_COMPLETION:   # salida corta: truncaria el JSON (None = desconocido, se deja pasar)
            continue
        rank = next((i for i, fam in enumerate(PREFERRED_FAMILIES) if fam in low), None)
        if rank is None:        # familia desconocida: no es un revisor de codigo confiable
            continue
        total = _params_b(m)
        if _active_b(m) is None and total >= DENSE_SLOW_B:
            # gigante denso: demasiado lento para el tier gratis. Se avisa para que la
            # exclusion sea visible (y no un buen modelo descartado en silencio).
            log(f"excluido por denso gigante (lento): {mid} (~{total:.0f}B densos)")
            continue
        size_tier = 0 if total >= SMALL_PARAMS_B else 1   # modelitos al fondo de la escalera
        cands.append((size_tier, rank, -total, -ctx, mid))
    cands.sort()
    vivos = {m.get("id") for m in data if isinstance(m, dict)}
    primero = [mid for mid in MEASURED_FIRST if mid in vivos]
    resto = [mid for _t, _r, _c, _x, mid in cands if mid not in primero]
    return (primero + resto)[:MAX_FREE_LADDER]


def load_free_models(api_key):
    """Escalera gratis fresca: usa el cache si tiene < 1 semana; si no, consulta
    /api/v1/models y lo refresca. Cae a FREE_MODELS (la semilla) si todo falla."""
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            cache = json.load(fh)
        if (time.time() - cache.get("fetched_epoch", 0) < CACHE_TTL_SECONDS
                and cache.get("free_models")):
            return cache["free_models"]
    except (OSError, ValueError):
        pass
    try:
        models = rank_free_models(_http_get_json(MODELS_URL, api_key))
    except Exception as exc:
        log(f"no se pudo refrescar el catalogo ({exc}); uso la escalera semilla")
        models = []
    if not models:
        return FREE_MODELS
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as fh:
            json.dump({"fetched_epoch": time.time(), "fetched_human": time.ctime(),
                       "free_models": models}, fh, indent=2)
    except OSError as exc:
        log(f"no se pudo escribir el cache de modelos ({exc})")
    log(f"escalera gratis refrescada: {', '.join(models)}")
    return models


# --- Cuarentena de modelos que se portan mal (2026-06-19) ---------------------
# Si un modelo escupe JSON basura o devuelve HTTP 4xx (esta roto, no solo saturado),
# se saca de la escalera por un cooldown y se anota en el log. Al expirar, se reintenta.
def _load_quarantine():
    """Dict {model_id: until_epoch} de modelos en cuarentena. {} si no hay archivo o
    esta corrupto (nunca revienta: una cuarentena perdida solo reintenta un modelo malo)."""
    try:
        with open(QUARANTINE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_quarantined(model, quarantine, now=None):
    """True si el modelo tiene una cuarentena vigente (su cooldown aun no expira)."""
    until = quarantine.get(model)
    if not isinstance(until, (int, float)):
        return False
    return (now if now is not None else time.time()) < until


def _append_log(line):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        log(f"no se pudo escribir el log ({exc})")


def quarantine_model(model, reason, cooldown=None):
    """Saca un modelo de la escalera por `cooldown` segundos (default el largo, 24h) y registra
    el motivo. Cooldown corto para fallas transitorias (JSON malo), largo para fallas duras
    (HTTP 4xx). Escritura atomica (tmp + os.replace): el JSON nunca queda a medias si dos
    procesos coinciden (en el peor caso se pierde una entrada, no se corrompe el archivo)."""
    cooldown = QUARANTINE_COOLDOWN_SECONDS if cooldown is None else cooldown
    until = time.time() + cooldown
    data = _load_quarantine()
    data[model] = until
    try:
        tmp = QUARANTINE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, QUARANTINE_PATH)
    except OSError as exc:
        log(f"no se pudo escribir la cuarentena ({exc})")
    _append_log(f"{time.ctime()}  CUARENTENA  {model}  ({reason})  hasta {time.ctime(until)}")
    log(f"modelo en cuarentena {cooldown // 3600}h: {model} ({reason})")


def retry_after_seconds(exc):
    """Segundos a esperar segun el header Retry-After (si la API lo manda). None si no
    esta o viene en formato fecha HTTP (que ignoramos: mejor saltar de modelo)."""
    try:
        val = exc.headers.get("Retry-After")
    except Exception:
        return None
    if not val:
        return None
    val = val.strip()
    return int(val) if val.isdigit() else None


def try_ladder(prompt, models, mode, exclude):
    """Primer modelo de la escalera que responda: (model_id, texto). None si todos fallan."""
    for model in models:
        if model in exclude:
            continue
        for attempt in range(1, RETRIES_PER_MODEL + 1):
            try:
                return model, call_model(prompt, model, mode)
            except urllib.error.HTTPError as exc:
                log(f"{model}: HTTP {exc.code} {exc.reason} (intento {attempt}/{RETRIES_PER_MODEL})")
                if exc.code == 429:
                    # Rate limit. Los :free suelen tener tope DIARIO: dormir poco no los
                    # desatura. Respeta Retry-After solo si es corto; si no, salta de modelo
                    # de inmediato en vez de quemar el backoff esperando algo que no cede.
                    wait = retry_after_seconds(exc)
                    if wait is not None and wait <= RETRY_AFTER_MAX and attempt < RETRIES_PER_MODEL:
                        time.sleep(wait)
                        continue
                    break  # saturado a nivel cuenta: siguiente modelo ya
                if exc.code in (408, 500, 502, 503, 504) and attempt < RETRIES_PER_MODEL:
                    time.sleep(BACKOFF_SECONDS * attempt)  # transitorio: backoff y reintenta
                    continue
                if 400 <= exc.code < 500 and exc.code not in (408, 429):
                    # 4xx (400/404/422...) = el modelo rechaza o ya no existe: esta roto,
                    # no solo saturado. A cuarentena. (429 rate limit y 408 timeout de red
                    # NO se castigan: no son culpa del modelo.)
                    quarantine_model(model, f"HTTP {exc.code} {exc.reason}")
                break  # no retryable o agotado: siguiente modelo
            except TruncatedResponse as exc:
                # Input muy grande para este modelo: saltar SIN cuarentena y sin reintentar
                # (reintentar con el mismo input truncaria igual). No es culpa del modelo.
                log(f"{exc}; salto de modelo (no lo castigo)")
                break
            except Exception as exc:
                log(f"{model}: {exc} (intento {attempt}/{RETRIES_PER_MODEL})")
                if attempt < RETRIES_PER_MODEL:
                    time.sleep(BACKOFF_SECONDS)
                    continue
                break
    return None


def parse_findings(text):
    """Extrae findings del texto del modelo. None si no es JSON utilizable."""
    raw = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    if fenced:
        raw = fenced.group(1).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    findings = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(findings, list):
        return None
    out = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        out.append({
            "severity": str(f.get("severity", "media")).lower().strip(),
            "location": str(f.get("location", "")).strip(),
            "quote": str(f.get("quote", "")),
            "problem": str(f.get("problem", "")).strip(),
            "fix": str(f.get("fix", "")).strip(),
        })
    return out


def normalize(s):
    return " ".join(s.split())


def verify_quotes(findings, source):
    """Separa findings con cita verificable en el input de los no verificables."""
    norm_source = normalize(source)
    ok, discarded = [], []
    for f in findings:
        q = normalize(f["quote"])
        if len(q) >= MIN_QUOTE_LEN and q in norm_source:
            ok.append(f)
        else:
            discarded.append(f)
    return ok, discarded


def get_verified_review(prompt, models, mode, exclude=frozenset()):
    """(model, findings_verificados, n_descartados) o None si ningun modelo sirvio."""
    tried = set(exclude)
    while True:
        result = try_ladder(prompt, models, mode, exclude=tried)
        if result is None:
            return None
        model, text = result
        findings = parse_findings(text)
        if findings is None:
            log(f"{model}: respuesta no es JSON valido; reintento correctivo")
            try:
                text2 = call_model(
                    prompt + "\n\nRECUERDA: responde SOLO el objeto JSON especificado, nada mas.",
                    model, mode,
                )
                findings = parse_findings(text2)
            except Exception as exc:
                log(f"{model}: reintento correctivo fallo: {exc}")
            if findings is None:
                log(f"{model}: descartado (no produce JSON); siguiente modelo")
                # Cooldown CORTO: el JSON malo suele ser transitorio (truncamiento por
                # max_tokens, mala suerte), no un modelo roto. No bancarlo 24h por un tropiezo.
                quarantine_model(model, "no produce JSON valido (ni tras reintento correctivo)",
                                 cooldown=QUARANTINE_SOFT_COOLDOWN_SECONDS)
                tried.add(model)
                continue
        ok, discarded = verify_quotes(findings, prompt)
        for d in discarded:
            log(f"{model}: finding DESCARTADO (cita no verificable): {d['problem'][:100]}")
        return model, ok, len(discarded)


def same_finding(a, b):
    qa, qb = normalize(a["quote"]), normalize(b["quote"])
    if qa and qb and (qa in qb or qb in qa):
        return True
    la, lb = normalize(a["location"]).lower(), normalize(b["location"]).lower()
    return bool(la) and la == lb


def model_family(model_id):
    """Familia del modelo para diversificar el consenso. Los proveedores dedicados
    (cerebras/gemini) son cada uno su propia familia; en OpenRouter la familia es el
    proveedor (segmento antes del '/'), en minusculas. gpt-oss-120b y gpt-oss-20b comparten
    'openai' (el mismo modelo grande/mini -> mismos puntos ciegos); qwen3-coder y qwen3-235b
    comparten 'qwen' (misma base). NO se usa PREFERRED_FAMILIES: ahi 'coder' es transversal
    y separaria qwen3-coder de qwen3-235b siendo la misma base. Un consenso real exige DOS
    familias distintas para que, cuando uno alucine, el otro lo cache de verdad."""
    provider, api_id, _ = resolve_provider(model_id)
    if provider == "agy":
        return "gemini"   # agy corre modelos Gemini: mismos puntos ciegos que la API de Gemini
    if provider != "openrouter":
        return provider
    return api_id.split("/", 1)[0].strip().lower()


def merge_consensus(fa, fb):
    merged, used_b = [], set()
    for a in fa:
        match = next((i for i, b in enumerate(fb) if i not in used_b and same_finding(a, b)), None)
        a = dict(a)
        if match is not None:
            used_b.add(match)
            a["confidence"] = "confirmado x2"
        else:
            a["confidence"] = "1 modelo (baja confianza)"
        merged.append(a)
    for i, b in enumerate(fb):
        if i not in used_b:
            b = dict(b)
            b["confidence"] = "1 modelo (baja confianza)"
            merged.append(b)
    return merged


SEV_ORDER = {"alta": 0, "media": 1, "baja": 2}


def render(findings, models, discarded_total):
    lines = [f"## Review via OpenRouter -- modelo(s): {', '.join(models)}"]
    if discarded_total:
        lines.append(
            f"_{discarded_total} finding(s) descartados por cita no verificable (anti-alucinacion)._"
        )
    if not findings:
        lines.append("")
        lines.append("Sin findings verificables. El contenido pasa la revision.")
        return "\n".join(lines)
    findings = sorted(findings, key=lambda f: SEV_ORDER.get(f["severity"], 1))
    for i, f in enumerate(findings, 1):
        conf = f" -- {f['confidence']}" if f.get("confidence") else ""
        lines.append("")
        lines.append(f"### {i}. [{f['severity'].upper()}] {f['location']}{conf}")
        lines.append(f"- Cita: `{f['quote'][:200]}`")
        lines.append(f"- Problema: {f['problem']}")
        if f["fix"]:
            lines.append(f"- Fix: {f['fix']}")
    return "\n".join(lines)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Revisor via OpenRouter con verificacion de citas")
    parser.add_argument("--prompt-file", required=True, help="Archivo con el prompt completo")
    parser.add_argument("--mode", default="review", choices=["review", "rescue"])
    parser.add_argument(
        "--model",
        default="auto",
        choices=["auto", "free", "paid", "consensus"],
        help=(
            "auto=escalera gratis con fallback a pagado barato; free=solo gratis; "
            "paid=solo pagado; consensus=dos modelos distintos con etiquetas de confianza"
        ),
    )
    args = parser.parse_args()

    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        log("ERROR: OPENROUTER_API_KEY no esta configurada en el entorno.")
        sys.exit(1)

    with open(args.prompt_file, encoding="utf-8") as f:
        prompt = f.read()

    # Escalera gratis fresca (cache semanal). En modo 'paid' no hace falta tocar el
    # catalogo, asi que se evita la llamada de red.
    if args.model == "paid":
        free_models = FREE_MODELS
    else:
        # Proveedores con cuota DEDICADA (gemma, gemini) van PRIMERO en la escalera; solo los
        # que tengan su key en el entorno. Luego la alberca :free de OpenRouter (auto-refrescada).
        dedicated = []
        for m in DEDICATED_FREE:
            key_env = resolve_provider(m)[2]
            if key_env is None:
                if agy_disponible():
                    dedicated.append(m)
                else:
                    log(f"omito {m}: no encuentro agy ({AGY_EXE})")
            elif os.environ.get(key_env):
                dedicated.append(m)
            else:
                log(f"omito {m}: falta {key_env} en el entorno")
        free_models = dedicated + load_free_models(api_key)
    # Saca de la escalera los modelos en cuarentena vigente (fallaron feo hace poco).
    quarantine = _load_quarantine()
    vigentes = [m for m in free_models if not _is_quarantined(m, quarantine)]
    if len(vigentes) < len(free_models):
        fuera = [m for m in free_models if m not in vigentes]
        log(f"en cuarentena (omitidos de la escalera): {', '.join(fuera)}")
    free_models = vigentes or free_models  # si TODO quedo en cuarentena, intentarlos igual
    # Claude con creditos prepagados del Max: escalon antes del pagado de OpenRouter.
    claude = []
    if anthropic_key():
        claude = [m for m in CLAUDE_CREDITS if not _is_quarantined(m, quarantine)]
    else:
        log("omito Claude: no hay key de creditos (CLAUDE_CREDITS_API_KEY ni archivo de llaves)")
    ladders = {
        "free": free_models,
        "paid": claude + PAID_MODELS,
        "auto": free_models + claude + PAID_MODELS,
        "consensus": free_models + claude + PAID_MODELS,
    }
    ladder = ladders[args.model]

    r1 = get_verified_review(prompt, ladder, args.mode)
    if r1 is None:
        log("ERROR: ningun modelo de la escalera respondio.")
        sys.exit(1)
    model1, f1, d1 = r1
    if model1 in PAID_MODELS:
        log(f"AVISO: se uso modelo PAGADO {model1} (los gratis fallaron)")

    if args.model != "consensus":
        print(render(f1, [model1], d1))
        return

    # Consenso REAL = dos FAMILIAS distintas. gpt-oss-120b y gpt-oss-20b son el mismo modelo
    # en grande y mini (mismos puntos ciegos): juntarlos da un consenso falso. Se excluye
    # TODA la familia del primer revisor, no solo el id puntual, para forzar otra familia.
    fam1 = model_family(model1)
    misma_familia = {m for m in ladder if model_family(m) == fam1}
    if len(misma_familia) > 1:
        otros = ", ".join(sorted(misma_familia - {model1}))
        log(f"consenso: excluyo la familia '{fam1}' del 2do revisor ({otros}) "
            "para no repetir puntos ciegos")
    r2 = get_verified_review(prompt, ladder, args.mode, exclude=misma_familia)
    if r2 is None:
        log("Solo un modelo respondio; consenso degradado a revision simple.")
        for f in f1:
            f["confidence"] = "1 modelo (sin consenso disponible)"
        print(render(f1, [model1], d1))
        return
    model2, f2, d2 = r2
    if model2 in PAID_MODELS:
        log(f"AVISO: se uso modelo PAGADO {model2} como segundo revisor")
    print(render(merge_consensus(f1, f2), [model1, model2], d1 + d2))


if __name__ == "__main__":
    main()
