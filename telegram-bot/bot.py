import os
import json
import logging
import httpx
from openai import OpenAI
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Configuración ──────────────────────────────────────────
TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
RADARR_URL = os.environ.get("RADARR_URL", "http://radarr:7878")
RADARR_API_KEY = os.environ["RADARR_API_KEY"]
SONARR_URL = os.environ.get("SONARR_URL", "http://sonarr:8989")
SONARR_API_KEY = os.environ["SONARR_API_KEY"]
# Plex corre en el host Windows, fuera de Docker. Sin token, check_plex queda desactivado.
PLEX_URL = os.environ.get("PLEX_URL", "http://host.docker.internal:32400")
PLEX_TOKEN = os.environ.get("PLEX_TOKEN", "")

DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
client = OpenAI(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    base_url="https://api.deepseek.com",
    timeout=60,
)
http = httpx.Client(timeout=30)

# ── Funciones de Radarr / Sonarr ───────────────────────────

def search_movie(query: str) -> list[dict]:
    """Busca películas en Radarr vía TMDB."""
    resp = http.get(
        f"{RADARR_URL}/api/v3/movie/lookup",
        params={"term": query},
        headers={"X-Api-Key": RADARR_API_KEY},
    )
    resp.raise_for_status()
    results = resp.json()[:5]
    return [
        {
            "title": m["title"],
            "year": m.get("year"),
            "tmdbId": m["tmdbId"],
            "overview": m.get("overview", "")[:200],
        }
        for m in results
    ]


def add_movie(tmdb_id: int, quality_profile_id: int = 1) -> str:
    """Agrega una película a Radarr para descarga."""
    # Primero obtener datos completos
    lookup = http.get(
        f"{RADARR_URL}/api/v3/movie/lookup/tmdb",
        params={"tmdbId": tmdb_id},
        headers={"X-Api-Key": RADARR_API_KEY},
    )
    lookup.raise_for_status()
    movie_data = lookup.json()

    # Obtener root folder
    folders = http.get(
        f"{RADARR_URL}/api/v3/rootfolder",
        headers={"X-Api-Key": RADARR_API_KEY},
    )
    root_path = folders.json()[0]["path"]

    payload = {
        "title": movie_data["title"],
        "tmdbId": tmdb_id,
        "year": movie_data.get("year"),
        "qualityProfileId": quality_profile_id,
        "rootFolderPath": root_path,
        "monitored": True,
        "addOptions": {"searchForMovie": True},  # Busca torrent de inmediato
    }

    resp = http.post(
        f"{RADARR_URL}/api/v3/movie",
        json=payload,
        headers={"X-Api-Key": RADARR_API_KEY},
    )
    if resp.status_code == 400 and "already been added" in resp.text.lower():
        return f"'{movie_data['title']}' ya está en tu biblioteca."
    resp.raise_for_status()
    return f"'{movie_data['title']}' agregada. Radarr buscará y descargará automáticamente."


def search_series(query: str) -> list[dict]:
    """Busca series en Sonarr vía TVDB."""
    resp = http.get(
        f"{SONARR_URL}/api/v3/series/lookup",
        params={"term": query},
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    resp.raise_for_status()
    results = resp.json()[:5]
    return [
        {
            "title": s["title"],
            "year": s.get("year"),
            "tvdbId": s["tvdbId"],
            "overview": s.get("overview", "")[:200],
        }
        for s in results
    ]


def add_series(tvdb_id: int, quality_profile_id: int = 1, only_future: bool = False) -> str:
    """Agrega una serie a Sonarr para descarga.

    only_future=True se usa cuando el usuario pidió un episodio puntual: asume que
    ya vio lo anterior, así que solo monitorea episodios futuros (no busca ni
    descarga el catálogo pasado). El episodio puntual pedido se descarga aparte
    con download_episode, que lo monitorea y busca explícitamente sin importar
    este ajuste.
    """
    lookup = http.get(
        f"{SONARR_URL}/api/v3/series/lookup",
        params={"term": f"tvdb:{tvdb_id}"},
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    lookup.raise_for_status()
    series_data = lookup.json()[0]

    folders = http.get(
        f"{SONARR_URL}/api/v3/rootfolder",
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    root_path = folders.json()[0]["path"]

    payload = {
        "title": series_data["title"],
        "tvdbId": tvdb_id,
        "qualityProfileId": quality_profile_id,
        "rootFolderPath": root_path,
        "monitored": True,
        "seasonFolder": True,
        "addOptions": {
            "monitor": "future" if only_future else "all",
            "searchForMissingEpisodes": not only_future,
        },
    }

    resp = http.post(
        f"{SONARR_URL}/api/v3/series",
        json=payload,
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    if resp.status_code == 400 and "already been added" in resp.text.lower():
        return f"'{series_data['title']}' ya está en tu biblioteca."
    resp.raise_for_status()
    if only_future:
        return (
            f"'{series_data['title']}' agregada. Solo se monitorean episodios futuros "
            "(no se va a descargar lo ya emitido, salvo el episodio puntual que pidas aparte)."
        )
    return f"'{series_data['title']}' agregada. Sonarr buscará y descargará automáticamente."

def search_episode(tvdb_id: int, season: int, episode: int) -> dict:
    """Busca un episodio específico de una serie en Sonarr."""
    # Primero verificar si la serie ya está en Sonarr
    resp = http.get(
        f"{SONARR_URL}/api/v3/series",
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    resp.raise_for_status()
    series_list = resp.json()

    series_id = None
    series_title = None
    for s in series_list:
        if s.get("tvdbId") == tvdb_id:
            series_id = s["id"]
            series_title = s["title"]
            break

    if not series_id:
        return {"error": "La serie no está en Sonarr. Primero agregala con add_series."}

    # Buscar el episodio
    resp = http.get(
        f"{SONARR_URL}/api/v3/episode",
        params={"seriesId": series_id},
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    resp.raise_for_status()
    episodes = resp.json()

    for ep in episodes:
        if ep["seasonNumber"] == season and ep["episodeNumber"] == episode:
            return {
                "series": series_title,
                "season": season,
                "episode": episode,
                "title": ep.get("title", "Sin título"),
                "episodeId": ep["id"],
                "hasFile": ep.get("hasFile", False),
                "monitored": ep.get("monitored", False),
            }

    return {"error": f"No se encontró S{season:02d}E{episode:02d} de {series_title}."}


def download_episode(episode_id: int) -> str:
    """Fuerza la búsqueda y descarga de un episodio específico."""
    # Marcar como monitoreado
    ep_resp = http.get(
        f"{SONARR_URL}/api/v3/episode/{episode_id}",
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    ep_resp.raise_for_status()
    ep_data = ep_resp.json()

    if ep_data.get("hasFile"):
        return f"'{ep_data.get('title', '')}' (S{ep_data['seasonNumber']:02d}E{ep_data['episodeNumber']:02d}) ya está descargado."

    # Activar monitoreo del episodio
    ep_data["monitored"] = True
    http.put(
        f"{SONARR_URL}/api/v3/episode/{episode_id}",
        json=ep_data,
        headers={"X-Api-Key": SONARR_API_KEY},
    )

    # Lanzar búsqueda del episodio
    command = {
        "name": "EpisodeSearch",
        "episodeIds": [episode_id],
    }
    resp = http.post(
        f"{SONARR_URL}/api/v3/command",
        json=command,
        headers={"X-Api-Key": SONARR_API_KEY},
    )
    resp.raise_for_status()
    return f"Buscando descarga para S{ep_data['seasonNumber']:02d}E{ep_data['episodeNumber']:02d} '{ep_data.get('title', '')}'. Sonarr te notificará cuando esté listo."


# ── Funciones de Plex ──────────────────────────────────────

def plex_get(path: str, **params) -> dict:
    resp = http.get(
        f"{PLEX_URL}{path}",
        params=params,
        headers={"X-Plex-Token": PLEX_TOKEN, "Accept": "application/json"},
    )
    resp.raise_for_status()
    return resp.json().get("MediaContainer", {})


def check_plex(query: str, season: int | None = None, episode: int | None = None) -> dict:
    """Busca en la biblioteca de Plex si ya hay una película o serie.

    Con season/episode, además dice si ese episodio puntual está disponible.
    """
    if not PLEX_TOKEN:
        return {"error": "Plex no está configurado (falta PLEX_TOKEN)."}

    container = plex_get("/hubs/search", query=query, limit=10)
    movies, shows = [], []
    for hub in container.get("Hub", []):
        for item in hub.get("Metadata", []):
            if item.get("type") == "movie":
                movies.append({"title": item["title"], "year": item.get("year")})
            elif item.get("type") == "show":
                shows.append({
                    "title": item["title"],
                    "year": item.get("year"),
                    "seasons": item.get("childCount"),
                    "episodes": item.get("leafCount"),
                    "ratingKey": item["ratingKey"],
                })

    if season is not None and episode is not None:
        for show in shows:
            leaves = plex_get(f"/library/metadata/{show['ratingKey']}/allLeaves")
            show["requested_episode_available"] = any(
                ep.get("parentIndex") == season and ep.get("index") == episode
                for ep in leaves.get("Metadata", [])
            )

    for show in shows:
        del show["ratingKey"]
    return {"movies": movies, "shows": shows, "found": bool(movies or shows)}


# ── Definición de tools para el modelo ────────────────────────

TOOLS = [
    {
        "name": "check_plex",
        "description": (
            "Revisa si una película o serie ya está en la biblioteca de Plex (lista "
            "para ver). Para series dice cuántas temporadas/episodios hay; si se pasan "
            "season y episode, dice si ese episodio puntual está disponible."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Título de la película o serie",
                },
                "season": {
                    "type": "integer",
                    "description": "Temporada (opcional, solo para un episodio puntual)",
                },
                "episode": {
                    "type": "integer",
                    "description": "Episodio (opcional, solo para un episodio puntual)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_movie",
        "description": "Busca películas por nombre. Usar cuando el usuario quiere una película.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Nombre de la película a buscar",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "add_movie",
        "description": "Agrega una película para descargar. Usar después de confirmar cuál quiere el usuario.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tmdb_id": {
                    "type": "integer",
                    "description": "TMDB ID de la película",
                }
            },
            "required": ["tmdb_id"],
        },
    },
    {
        "name": "search_series",
        "description": "Busca series de TV por nombre.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Nombre de la serie a buscar",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "add_series",
        "description": "Agrega una serie para descargar.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tvdb_id": {
                    "type": "integer",
                    "description": "TVDB ID de la serie",
                },
                "only_future": {
                    "type": "boolean",
                    "description": (
                        "True cuando el usuario pidió un episodio puntual y la serie "
                        "todavía no estaba agregada (se asume que ya vio los episodios "
                        "anteriores): solo monitorea y descarga episodios futuros, no el "
                        "catálogo pasado. False (default) cuando pidió la serie completa."
                    ),
                },
            },
            "required": ["tvdb_id"],
        },
    },
    {
        "name": "search_episode",
        "description": "Busca un episodio específico de una serie que ya está en Sonarr. Usar cuando el usuario pide un capítulo puntual.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tvdb_id": {
                    "type": "integer",
                    "description": "TVDB ID de la serie",
                },
                "season": {
                    "type": "integer",
                    "description": "Número de temporada",
                },
                "episode": {
                    "type": "integer",
                    "description": "Número de episodio",
                },
            },
            "required": ["tvdb_id", "season", "episode"],
        },
    },
    {
        "name": "download_episode",
        "description": "Descarga un episodio específico. Usar después de search_episode cuando el usuario confirme.",
        "input_schema": {
            "type": "object",
            "properties": {
                "episode_id": {
                    "type": "integer",
                    "description": "ID del episodio en Sonarr (obtenido de search_episode)",
                }
            },
            "required": ["episode_id"],
        },
    },
]

def _to_openai_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


SYSTEM_PROMPT = """Sos un asistente de media server. Ayudás al usuario a buscar y descargar 
películas y series. 

Flujo para películas:
1. El usuario pide algo (ej: "quiero ver Oppenheimer")
2. Usá search_movie para buscar
3. Mostrá los resultados y preguntá cuál quiere
4. Cuando confirme, usá add_movie

Flujo para series completas:
1. Usá search_series para buscar
2. Mostrá resultados y confirmá
3. Usá add_series para agregar toda la serie

Flujo para episodios específicos:
1. Si el usuario pide un capítulo puntual (ej: "S02E05 de Breaking Bad")
2. Primero buscá la serie con search_series
3. Si la serie no está agregada, usá add_series con only_future=true (asumimos que
   ya vio los episodios anteriores, así que no se descarga el catálogo pasado,
   solo lo que salga de ahí en adelante)
4. Después usá search_episode con el tvdb_id, temporada y episodio
5. Confirmá con el usuario y usá download_episode (esto descarga el episodio
   puntual sin importar el ajuste only_future)

Consultar la biblioteca:
- Si el usuario pregunta si ya tiene algo (ej: "¿tengo Oppenheimer?", "¿está
  The Office en Plex?", "¿tengo el S03E04 de Dark?"), usá check_plex
- Si no está, ofrecé descargarlo con los flujos de arriba
- Antes de descargar algo, revisá con check_plex si ya está en Plex y avisá
  si es así

Reglas:
- Respondé siempre en español
- Sé conciso, esto es un chat de Telegram
- Si no estás seguro si es serie o película, preguntá
- Mostrá máximo 3-5 resultados para elegir
- Usá emojis para que sea amigable (🎬 películas, 📺 series, ✅ confirmado, etc.)
- Todo se descarga en 1080p automáticamente
- Escribí texto plano: no uses Markdown (nada de **negritas**, _cursivas_, # títulos ni `código`);
  Telegram muestra esos símbolos tal cual. Para listas usá números o guiones simples
"""

# ── Historial de conversación por chat ─────────────────────
OPENAI_TOOLS = _to_openai_tools(TOOLS)

conversations: dict[int, list] = {}
MAX_HISTORY = 20


def get_history(chat_id: int) -> list:
    if chat_id not in conversations:
        conversations[chat_id] = []
    return conversations[chat_id]


# ── Procesar con el modelo ───────────────────────────────────

def trim_history(history: list) -> None:
    """Recorta el historial a MAX_HISTORY sin partir pares tool_calls/tool.

    El historial tiene que empezar con un mensaje del usuario: si el corte deja
    al principio un mensaje `tool` (cuyo assistant con tool_calls quedó afuera),
    la API responde 400.
    """
    if len(history) <= MAX_HISTORY:
        return
    start = len(history) - MAX_HISTORY
    while start < len(history) and history[start]["role"] != "user":
        start += 1
    history[:] = history[start:]


def process_message(chat_id: int, user_message: str) -> str:
    history = get_history(chat_id)
    turn_start = len(history)
    history.append({"role": "user", "content": user_message})

    try:
        return _run_turn(history)
    except Exception:
        # Deshacer el turno incompleto para no dejar el historial corrupto
        # (ej. un tool_calls sin sus mensajes `tool`)
        del history[turn_start:]
        raise
    finally:
        trim_history(history)


def _call_model(history: list):
    # Sin thinking: elegir tools y redactar la respuesta no lo necesita, y así
    # no hay que devolver reasoning_content en cada turno.
    return client.chat.completions.create(
        model=DEEPSEEK_MODEL,
        max_tokens=1024,
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
        tools=OPENAI_TOOLS,
        extra_body={"thinking": {"type": "disabled"}},
    )


def _run_tool(tool_name: str, tool_input: dict) -> dict:
    if tool_name == "check_plex":
        return check_plex(
            tool_input["query"],
            tool_input.get("season"),
            tool_input.get("episode"),
        )
    if tool_name == "search_movie":
        return search_movie(tool_input["query"])
    if tool_name == "add_movie":
        return add_movie(tool_input["tmdb_id"])
    if tool_name == "search_series":
        return search_series(tool_input["query"])
    if tool_name == "add_series":
        return add_series(
            tool_input["tvdb_id"],
            only_future=tool_input.get("only_future", False),
        )
    if tool_name == "search_episode":
        return search_episode(
            tool_input["tvdb_id"],
            tool_input["season"],
            tool_input["episode"],
        )
    if tool_name == "download_episode":
        return download_episode(tool_input["episode_id"])
    return {"error": f"Tool desconocido: {tool_name}"}


def _run_turn(history: list) -> str:
    response = _call_model(history)

    # Procesar tool calls en loop
    while response.choices[0].message.tool_calls:
        message = response.choices[0].message

        # Agregar respuesta del asistente al historial (como dict plano)
        history.append(
            {
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in message.tool_calls
                ],
            }
        )

        # Ejecutar cada tool call; cada una necesita su mensaje `tool`
        for tc in message.tool_calls:
            tool_name = tc.function.name
            try:
                # `arguments` es un string JSON y puede venir inválido
                tool_input = json.loads(tc.function.arguments or "{}")
                logger.info(f"Tool call: {tool_name}({tool_input})")
                result = _run_tool(tool_name, tool_input)
            except Exception as e:
                logger.error(f"Error en {tool_name}: {e}")
                result = {"error": str(e)}

            history.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

        # Siguiente iteración con el modelo
        response = _call_model(history)

    final_text = response.choices[0].message.content or ""
    history.append({"role": "assistant", "content": final_text})
    return final_text


# ── Handlers de Telegram ──────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 ¡Hola! Soy tu asistente de media.\n\n"
        "Pedime cualquier película o serie y la busco y pongo a descargar.\n\n"
        "Ejemplos:\n"
        '• "Quiero ver Oppenheimer"\n'
        '• "Descargá Breaking Bad"\n'
        '• "Buscá la última de Nolan"'
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user_msg = update.message.text

    # Indicador de "escribiendo..."
    await update.message.chat.send_action("typing")

    try:
        # Red de seguridad: si el modelo igual manda negritas, no mostrar los asteriscos
        reply = process_message(chat_id, user_msg).replace("**", "")
        await update.message.reply_text(reply)
    except Exception as e:
        logger.error(f"Error: {e}")
        await update.message.reply_text(
            "❌ Hubo un error procesando tu mensaje. Intentá de nuevo."
        )


# ── Main ──────────────────────────────────────────────────

def main():
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot iniciado!")
    app.run_polling()


if __name__ == "__main__":
    main()