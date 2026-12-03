"""Puente HTTP hacia un LLM (DeepSeek) para otros servicios de la casa.

En vez de que cada servicio tenga su propia API key, le piden el mensaje a
este servicio. (Antes hablaba con Claude y se llamaba claude-api; el contrato
`/ask` se mantiene igual para no tocar a los servicios que lo usan.)

    POST /ask
    Authorization: Bearer <DEEPSEEK_API_TOKEN>
    {"prompt": "...", "system": "...", "model": "...", "effort": "low",
     "max_tokens": 1024, "timeout": 10}

    200 -> {"text": "...", "stop_reason": "end_turn", "request_id": "...",
            "usage": {"input_tokens": N, "output_tokens": N}}
    (stop_reason: end_turn | max_tokens | refusal | stop_sequence)
    400 cuerpo inválido · 401 token incorrecto · 502 error de la API · 504 timeout

Solo `prompt` es obligatorio. Cada pedido es independiente (sin memoria).
"""

import hmac
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import openai
from openai import OpenAI

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("deepseek-api")

API_TOKEN = os.environ.get("DEEPSEEK_API_TOKEN", "")
if not API_TOKEN:
    # Con el token vacío, "Authorization: Bearer " (sin valor) pasaría la
    # autenticación y cualquiera en la red podría gastar la cuenta.
    raise SystemExit("DEEPSEEK_API_TOKEN está vacío o no definido: configúralo en el .env")
PORT = int(os.environ.get("PORT", "8787"))
BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEFAULT_MODEL = os.environ.get("DEEPSEEK_DEFAULT_MODEL", "deepseek-flash")
DEFAULT_MAX_TOKENS = int(os.environ.get("DEEPSEEK_DEFAULT_MAX_TOKENS", "1024"))
# Tope para que un servicio no pueda disparar respuestas enormes (y caras).
MAX_TOKENS_CAP = int(os.environ.get("DEEPSEEK_MAX_TOKENS_CAP", "4096"))
DEFAULT_TIMEOUT = float(os.environ.get("DEEPSEEK_DEFAULT_TIMEOUT", "60"))
MAX_BODY_BYTES = 200_000
# Si la conexión con la API falla al instante, se reintenta dentro del timeout
# del propio pedido: hasta CONNECT_RETRIES veces, CONNECT_RETRY_DELAY s aparte.
CONNECT_RETRIES = int(os.environ.get("DEEPSEEK_CONNECT_RETRIES", "2"))
CONNECT_RETRY_DELAY = float(os.environ.get("DEEPSEEK_CONNECT_RETRY_DELAY", "2"))
# Niveles que aceptan los llamadores -> reasoning_effort de DeepSeek
# (que solo distingue low / high / max).
EFFORTS = {"low": "low", "medium": "high", "high": "high", "xhigh": "high", "max": "max"}
STOP_REASONS = {"stop": "end_turn", "length": "max_tokens", "content_filter": "refusal"}

# max_retries=0: quien llama decide si reintenta; acá un reintento silencioso
# solo haría que su timeout venza sin recibir respuesta.
client = OpenAI(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    base_url=BASE_URL,
    max_retries=0,
)


class BadRequest(Exception):
    pass


def parse_request(body: dict) -> tuple[dict, float]:
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise BadRequest("'prompt' es obligatorio y debe ser texto")
    system = body.get("system")
    if system is not None and not isinstance(system, str):
        raise BadRequest("'system' debe ser texto")
    model = body.get("model") or DEFAULT_MODEL
    if not isinstance(model, str):
        raise BadRequest("'model' debe ser texto")
    try:
        max_tokens = min(int(body.get("max_tokens") or DEFAULT_MAX_TOKENS), MAX_TOKENS_CAP)
        timeout = float(body.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        raise BadRequest("'max_tokens' y 'timeout' deben ser números")
    if max_tokens < 1 or timeout <= 0:
        raise BadRequest("'max_tokens' y 'timeout' deben ser positivos")

    messages = [{"role": "user", "content": prompt}]
    if system:
        messages.insert(0, {"role": "system", "content": system})
    params = {"model": model, "max_tokens": max_tokens, "messages": messages}
    effort = body.get("effort")
    if effort is not None:
        if effort not in EFFORTS:
            raise BadRequest(f"'effort' debe ser uno de {sorted(EFFORTS)}")
        params["reasoning_effort"] = EFFORTS[effort]
    return params, timeout


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._reply(200, {"ok": True})
        else:
            self._reply(404, {"error": "no encontrado"})

    def do_POST(self) -> None:
        if self.path != "/ask":
            self._reply(404, {"error": "no encontrado"})
            return
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode(), f"Bearer {API_TOKEN}".encode()):
            self._reply(401, {"error": "token inválido"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise BadRequest("cuerpo vacío o demasiado grande")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise BadRequest("el cuerpo debe ser un objeto JSON")
            params, timeout = parse_request(body)
        except (BadRequest, ValueError) as exc:
            self._reply(400, {"error": str(exc)})
            return

        caller = self.headers.get("X-Caller", self.client_address[0])
        deadline = time.monotonic() + timeout
        attempt = 0
        while True:
            try:
                remaining = deadline - time.monotonic()
                response = client.with_options(timeout=remaining).chat.completions.create(**params)
                break
            except openai.APITimeoutError:
                log.warning("[%s] timeout tras %ss (model=%s)", caller, timeout, params["model"])
                self._reply(504, {"error": "el modelo no respondió a tiempo"})
                return
            except openai.APIStatusError as exc:
                log.warning("[%s] la API respondió %s: %s", caller, exc.status_code, exc.message)
                self._reply(502, {"error": f"la API respondió {exc.status_code}", "detail": exc.message})
                return
            except openai.APIConnectionError as exc:
                attempt += 1
                # Only retry if there's still time for a real attempt after the pause.
                if attempt <= CONNECT_RETRIES and deadline - time.monotonic() > CONNECT_RETRY_DELAY + 1:
                    log.info("[%s] sin conexión con la API (intento %d), reintentando: %s", caller, attempt, exc)
                    time.sleep(CONNECT_RETRY_DELAY)
                    continue
                log.warning("[%s] sin conexión con la API tras %d intentos: %s", caller, attempt, exc)
                self._reply(502, {"error": "no se pudo conectar con la API de DeepSeek"})
                return

        choice = response.choices[0]
        text = (choice.message.content or "").strip()
        stop_reason = STOP_REASONS.get(choice.finish_reason, choice.finish_reason)
        usage = response.usage
        log.info(
            "[%s] model=%s stop=%s in=%s out=%s request_id=%s",
            caller, params["model"], stop_reason,
            usage.prompt_tokens, usage.completion_tokens, response.id,
        )
        self._reply(200, {
            "text": text,
            "stop_reason": stop_reason,
            "request_id": response.id,
            "usage": {
                "input_tokens": usage.prompt_tokens,
                "output_tokens": usage.completion_tokens,
            },
        })

    def log_message(self, format: str, *args) -> None:
        pass  # el log útil ya lo hace do_POST


def main() -> None:
    log.info("deepseek-api escuchando en :%s (api=%s, modelo por defecto=%s)", PORT, BASE_URL, DEFAULT_MODEL)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
