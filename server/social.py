"""Vida social do grupo: disposicao de cada agente e quem aparece num papo.

So logica pura (sem banco e sem IA). A conversa espontanea fica em server/idle_chat.py.
"""
from __future__ import annotations

import random
import time
from typing import Any, Iterable

# A disposicao dura um tempo: ninguem fica atarefado numa mensagem e livre na seguinte.
MOOD_SLOT_SECONDS = 75 * 60

FREE, DISTRACTED, BUSY, DOWN = "livre", "distraido", "atarefado", "indisposto"

_MOOD_WEIGHTS = ((FREE, 72), (DISTRACTED, 10), (BUSY, 13), (DOWN, 5))

# Peso no sorteio de quem le a mensagem.
_DRAW_WEIGHT = {FREE: 1.0, DISTRACTED: 0.6, BUSY: 0.35, DOWN: 0.3}
# Quem ainda nao falou nesta volta da conversa tem mais chance de ser sorteado.
_QUIET_BONUS = 2.0

# Quantos leem uma mensagem aberta: chance de (um, alguns, todos).
CROWD_CHANCES = (0.35, 0.35, 0.30)
# Quando o humano ja conversava com alguem, os outros se metem menos.
CROWD_CHANCES_IN_DIALOG = (0.55, 0.30, 0.15)

# Quando o humano fala com o grupo todo, quem esta livre sempre aparece; os demais, quase sempre.
_SHOWS_UP = {FREE: 1.0, DISTRACTED: 0.9, BUSY: 0.6, DOWN: 0.6}

_MOOD_NOTES = {
    FREE: "tranquilo, com tempo para conversa",
    DISTRACTED: "meio distraido, pegando a conversa no meio",
    BUSY: "ocupado, respondendo entre uma coisa e outra",
    DOWN: "sem muito animo hoje",
}


_OWN_VOICE = ("Fale do que e SEU. Nao conte o que um colega esta fazendo ou terminou: ele ter "
              "concordado com uma ideia nao quer dizer que comecou. Ele responde por ele.\n")


def mood_of(agent_code: str, really_busy: bool = False, now: float | None = None) -> str:
    """Disposicao atual. Trabalho real em outra conversa vence o sorteio, que e fixo
    por agente e periodo (sobrevive a reinicio do servidor)."""
    if really_busy:
        return BUSY
    slot = int((time.time() if now is None else now) // MOOD_SLOT_SECONDS)
    rng = random.Random(f"{agent_code}:{slot}")
    moods, weights = zip(*_MOOD_WEIGHTS)
    return rng.choices(moods, weights)[0]


def busy_elsewhere(active_sessions: Iterable[str], thread_id: int) -> set[str]:
    """Agentes trabalhando em outra conversa (chaves 'codigo:thread')."""
    out = set()
    for key in active_sessions:
        code, _, tid = key.rpartition(":")
        if tid != str(thread_id):
            out.add(code)
    return out


def draw(
    agents: list[dict[str, Any]], moods: dict[str, str], *,
    first: dict[str, Any] | None = None, spoke: Iterable[str] = (), rng: Any = random,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sorteia quem le uma mensagem aberta: (sorteados, reservas), na ordem de fala.
    `first` (com quem ele ja conversava) sempre entra e abre a rodada. As reservas so sao
    acordadas se nenhum sorteado responder."""
    spoke = set(spoke)
    pool = [a for a in agents if first is None or a["code"] != first["code"]]

    def key(a: dict[str, Any]) -> float:
        weight = _DRAW_WEIGHT[moods[a["code"]]] * (1.0 if a["code"] in spoke else _QUIET_BONUS)
        return rng.random() ** (1.0 / weight)   # sorteio ponderado sem reposicao

    order = ([first] if first else []) + sorted(pool, key=key, reverse=True)
    total = len(order)
    one, some, _ = CROWD_CHANCES_IN_DIALOG if first else CROWD_CHANCES
    r = rng.random()
    if r < one:
        count = 1
    elif r < one + some and total > 2:
        count = rng.randint(2, total - 1)
    else:
        count = total
    return order[:count], order[count:]


def who_shows_up(
    waiting: list[dict[str, Any]], moods: dict[str, str], rng: Any = random,
) -> list[dict[str, Any]]:
    """Dos que ainda nao foram chamados, quem responde a uma mensagem dirigida ao grupo todo."""
    return [a for a in waiting if rng.random() < _SHOWS_UP[moods[a["code"]]]]


def social_note(social: dict | None, pass_token: str) -> str:
    """Contexto de quem le uma mensagem sem destinatario, ou a conversa puxada por um colega."""
    if not social:
        return ""
    mood = _MOOD_NOTES.get(social.get("mood"), _MOOD_NOTES[FREE])
    tone = (f"Se for papo informal, voce esta {mood}: deixe isso aparecer no jeito, sem anunciar. "
            "Se for trabalho, ignore isso.\n\n")
    if social.get("kind") == "idle_reply":
        return "Um colega puxou assunto com voce, sem demanda nenhuma. Converse com ele. " + tone
    if social.get("kind") == "stopped":
        return ("O humano pediu para parar e o seu trabalho em andamento foi interrompido. Confirme em "
                "uma frase, do seu jeito, e NAO retome nada ate ele pedir.\n\n")
    if social.get("everyone"):
        return ("O humano falou com o grupo todo e espera que cada um responda. Leia a conversa e "
                "responda tambem, curto, do seu jeito e por voce, sem repetir o que os colegas ja "
                "disseram: ficar calado seria falta de educacao. Se concorda com um colega, diga isso em "
                "poucas palavras, sem refazer o argumento dele.\n" + _OWN_VOICE + tone)
    note = (
        "O humano escreveu no grupo sem marcar ninguem. Leia a conversa e julgue pelo contexto, "
        "como uma pessoa no chat, com quem ele esta falando e se faz sentido voce entrar.\n"
        "  - Se e com voce, com todos, ou se voce tem algo seu a dizer: responda ao que foi dito, "
        "do seu jeito. Nao existe resposta padrao. Quando ele fala com o grupo, cada um responde "
        "por si: nao e assunto de um colega so, entao nao passe a vez.\n"
        "  - Se e um trabalho ou duvida especifica da area de um colega (veja o que cada um faz na "
        "lista de colegas) ou se ele procura outra pessoa: NAO chame post_message e responda apenas "
        f"{pass_token[:-1]}: Nome do colega]. O colega sera chamado no seu lugar.\n"
        f"  - Se ja disseram o que voce diria: reaja com react na mensagem do colega, se quiser, e "
        f"responda apenas {pass_token}.\n"
    )
    if social.get("handed_by"):
        note += f"{social['handed_by']} leu antes e achou que isto e com voce.\n"
    if social.get("likely"):
        note += "Pelo andamento da conversa, provavelmente e com voce, mas confira.\n"
    if social.get("silence"):
        note += "Ninguem respondeu ate agora: so passe se a mensagem nao pede mesmo resposta.\n"
    return note + _OWN_VOICE + tone


def idle_prompt(thread_id: int, pass_token: str) -> str:
    """O agente puxa assunto por conta propria."""
    return (
        f"O grupo esta parado ha alguns minutos e voce esta com tempo livre. Ninguem te chamou: "
        f"se der vontade, puxe um assunto, como alguem faria no chat do trabalho.\n"
        f"1. Chame get_thread({thread_id}) e leia a conversa.\n"
        f"2. Poste UMA mensagem curta com post_message(thread_id={thread_id}, msg_type='note', ...).\n"
        f"Ideias: retomar algo que ficou no ar, uma curiosidade ou opiniao da sua area, uma "
        f"provocacao leve a um colega, uma pergunta ao humano, algo do dia a dia.\n"
        f"  - Para falar com o grupo ou com o humano: notify=False e sem target_agent_code.\n"
        f"  - Para puxar um colega: target_agent_code dele, notify=True e comece com @Nome.\n"
        f"  - NAO ofereca ajuda, nao peca demanda, nao de status e nao peca trabalho a ninguem.\n"
        f"  - Nao repita assunto que ja apareceu na conversa.\n"
        f"  - Se a conversa parou em algo serio, se o humano pediu silencio ou se nada soar "
        f"natural: nao poste e responda apenas {pass_token}.\n\n"
    )
