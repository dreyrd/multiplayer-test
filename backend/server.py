"""
╔══════════════════════════════════════════════════════════════════════════╗
║          Square Battle Arena — Servidor Autoritativo                     ║
║          Tecnologia : Python 3.11+ | FastAPI | Uvicorn                   ║
║          WebSocket  : ws://localhost:8000/ws                             ║
╠══════════════════════════════════════════════════════════════════════════╣
║  INSTALAÇÃO DAS DEPENDÊNCIAS                                             ║
║    pip install -r requirements.txt                                       ║
║                                                                          ║
║  COMO RODAR                                                              ║
║    python server.py                                                      ║
║    — ou —                                                                ║
║    uvicorn server:app --host 0.0.0.0 --port 8000 --reload               ║
╚══════════════════════════════════════════════════════════════════════════╝

Arquitetura
-----------
  * Um WebSocket endpoint em /ws recebe conexões dos clientes (browsers).
  * Cada cliente recebe um objeto Player criado na memória com posição
    aleatória, HP=100 e uma cor HEX única.
  * Uma task assíncrona (game_loop) executa ~60x por segundo e é responsável
    por TODA a física: gravidade, movimento, pulo, fricção, tiros e colisões.
  * Ao final de cada tick, o estado completo do mundo é serializado em JSON
    e enviado (broadcast) para todos os clientes conectados.
  * O frontend apenas envia inputs e desenha o que recebe — não calcula nada.
"""

import asyncio
import json
import random
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Dict, List, Set

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
import uvicorn


# ════════════════════════════════════════════════════════════════════════
# CONFIGURAÇÕES DA ARENA
# ════════════════════════════════════════════════════════════════════════

CANVAS_W = 800          # largura do canvas (pixels)
CANVAS_H = 400          # altura do canvas (pixels)
GROUND_H = 20           # altura da faixa de chão (pixels, parte de baixo)
PLAYER_W = 30           # largura do sprite do jogador
PLAYER_H = 30           # altura do sprite do jogador

# Y máximo que o jogador pode ocupar (topo do quadrado sentado no chão)
# CANVAS_H - GROUND_H - PLAYER_H = 400 - 20 - 30 = 350
GROUND_LIMIT: float = float(CANVAS_H - GROUND_H - PLAYER_H)

SPAWN_Y: float = 60.0   # Y de spawn / respawn (perto do topo)

# ── Física ───────────────────────────────────────────────────────────────
GRAVITY      = 0.55     # aceleração gravitacional adicionada ao dy por frame
MAX_FALL_SPD = 14.0     # velocidade máxima de queda
MOVE_ACCEL   = 1.2      # aceleração horizontal aplicada por frame pressionado
MAX_MOVE_SPD = 5.0      # velocidade horizontal máxima
FRICTION     = 0.80     # fator de fricção aplicado ao dx quando nenhuma tecla pressionada
JUMP_FORCE   = -12.0    # impulso vertical no pulo (negativo = para cima)

# ── Projéteis ────────────────────────────────────────────────────────────
PROJ_SPEED   = 12       # velocidade horizontal absoluta (pixels/frame)
PROJ_W       = 12       # largura do projétil
PROJ_H       = 8        # altura do projétil
PROJ_DAMAGE  = 15       # dano causado ao colidir
SHOOT_CD     = 30       # cooldown em frames entre tiros (≈ 0,5 s a 60 fps)

# ── Jogadores ────────────────────────────────────────────────────────────
MAX_HP       = 100
TICK_RATE    = 1.0 / 60 # segundos por frame (alvo de 60 fps)

# Paleta de cores HEX para os jogadores (vai rodando em ciclo)
PLAYER_COLORS: List[str] = [
    "#3498db", "#e74c3c", "#2ecc71", "#9b59b6",
    "#f39c12", "#1abc9c", "#e67e22", "#e91e63",
    "#00bcd4", "#ff5722", "#8bc34a", "#673ab7",
]


# ════════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ════════════════════════════════════════════════════════════════════════

@dataclass
class Player:
    """
    Representa um jogador ativo na partida.
    O objeto WebSocket fica guardado aqui para facilitar o broadcast.
    """
    pid:      str
    ws:       WebSocket
    x:        float
    y:        float
    dx:       float = 0.0     # velocidade horizontal atual
    dy:       float = 0.0     # velocidade vertical atual
    color:    str   = "#3498db"
    hp:       int   = MAX_HP
    max_hp:   int   = MAX_HP
    facing:   int   = 1       # direção: 1 = direita, -1 = esquerda
    shoot_cd: int   = 0       # frames restantes de cooldown
    on_ground: bool = False   # flag: jogador está no chão?

    # Estado atual das teclas (atualizado quando o cliente envia input)
    keys: Dict[str, bool] = field(default_factory=lambda: {
        "left": False, "right": False, "jump": False, "shoot": False
    })


@dataclass
class Projectile:
    """Representa um projétil em voo na arena."""
    pid:      str
    x:        float
    y:        float
    dx:       float    # velocidade horizontal (positiva = direita)
    color:    str
    owner_id: str      # ID do jogador que atirou (imune à própria bala)
    width:    int = PROJ_W
    height:   int = PROJ_H


# ════════════════════════════════════════════════════════════════════════
# ESTADO GLOBAL DO JOGO
# (acessado tanto pelo endpoint WebSocket quanto pelo game loop)
# ════════════════════════════════════════════════════════════════════════

players:     Dict[str, Player]     = {}
projectiles: List[Projectile]      = []
_color_idx:  int                   = 0  # índice rotativo de cores


# ── Helpers ──────────────────────────────────────────────────────────────

def _pick_color() -> str:
    """Retorna a próxima cor da paleta de forma rotativa."""
    global _color_idx
    color = PLAYER_COLORS[_color_idx % len(PLAYER_COLORS)]
    _color_idx += 1
    return color


def _random_spawn_x() -> float:
    """Posição X aleatória segura para spawn/respawn."""
    return float(random.randint(60, CANVAS_W - 60 - PLAYER_W))


def _aabb(ax: float, ay: float, aw: int, ah: int,
          bx: float, by: float, bw: int, bh: int) -> bool:
    """
    Teste de colisão AABB (Axis-Aligned Bounding Box) entre dois retângulos.
    Retorna True se os retângulos se sobrepõem.
    """
    return (ax < bx + bw and ax + aw > bx and
            ay < by + bh and ay + ah > by)


# ════════════════════════════════════════════════════════════════════════
# GAME LOOP  —  o coração autoritativo do servidor
# ════════════════════════════════════════════════════════════════════════

async def game_loop() -> None:
    """
    Loop principal do jogo, executado como task asyncio a ~60 fps.

    A cada frame (tick) o loop:
      1. Processa física de cada jogador (gravidade, movimento, pulo)
      2. Cria projéteis quando o jogador atira
      3. Move e filtra projéteis fora de tela
      4. Detecta colisões projétil ↔ jogador (AABB)
      5. Aplica dano / morte / respawn
      6. Serializa o estado e faz broadcast para todos os clientes
    """
    print("[LOOP] Game loop iniciado — alvo 60 fps")

    while True:
        tick_start = time.monotonic()

        # ─────────────────────────────────────────────────────────────────
        # 1. FÍSICA DOS JOGADORES
        # ─────────────────────────────────────────────────────────────────
        for p in list(players.values()):

            # ── Movimento Horizontal ──────────────────────────────────────
            if p.keys["left"]:
                p.dx -= MOVE_ACCEL
                p.facing = -1
            if p.keys["right"]:
                p.dx += MOVE_ACCEL
                p.facing = 1

            # Limita velocidade horizontal ao máximo permitido
            p.dx = max(-MAX_MOVE_SPD, min(MAX_MOVE_SPD, p.dx))

            # Fricção: desacelera quando nenhuma tecla horizontal pressionada
            if not p.keys["left"] and not p.keys["right"]:
                p.dx *= FRICTION
                if abs(p.dx) < 0.1:   # elimina micro-deslizamento
                    p.dx = 0.0

            # ── Pulo — só permitido quando está no chão ───────────────────
            if p.keys["jump"] and p.on_ground:
                p.dy = JUMP_FORCE
                p.on_ground = False

            # ── Gravidade ─────────────────────────────────────────────────
            p.dy += GRAVITY
            if p.dy > MAX_FALL_SPD:
                p.dy = MAX_FALL_SPD

            # ── Atualiza Posição ──────────────────────────────────────────
            p.x += p.dx
            p.y += p.dy

            # ── Limites Horizontais (paredes) ─────────────────────────────
            if p.x < 0:
                p.x  = 0.0
                p.dx = 0.0
            elif p.x + PLAYER_W > CANVAS_W:
                p.x  = float(CANVAS_W - PLAYER_W)
                p.dx = 0.0

            # ── Colisão com o Chão ────────────────────────────────────────
            if p.y >= GROUND_LIMIT:
                p.y        = GROUND_LIMIT
                p.dy       = 0.0
                p.on_ground = True
            else:
                p.on_ground = False

            # ── Cooldown do Tiro ──────────────────────────────────────────
            if p.shoot_cd > 0:
                p.shoot_cd -= 1

            # ── Disparo ───────────────────────────────────────────────────
            if p.keys["shoot"] and p.shoot_cd == 0:
                # Posição X de origem: à frente do jogador conforme direção
                proj_x = (
                    p.x + PLAYER_W if p.facing == 1
                    else p.x - PROJ_W
                )
                # Posição Y centralizada verticalmente no sprite
                proj_y = p.y + (PLAYER_H // 2) - (PROJ_H // 2)

                projectiles.append(Projectile(
                    pid      = str(uuid.uuid4()),
                    x        = float(proj_x),
                    y        = float(proj_y),
                    dx       = float(PROJ_SPEED * p.facing),
                    color    = p.color,   # bala tem a cor do atirador
                    owner_id = p.pid,
                ))
                p.shoot_cd = SHOOT_CD

        # ─────────────────────────────────────────────────────────────────
        # 2. ATUALIZAÇÃO DOS PROJÉTEIS
        # ─────────────────────────────────────────────────────────────────
        to_destroy: Set[str] = set()

        for proj in projectiles:
            proj.x += proj.dx
            # Marca para destruição se sair da tela horizontalmente
            if proj.x + proj.width < 0 or proj.x > CANVAS_W:
                to_destroy.add(proj.pid)

        # ─────────────────────────────────────────────────────────────────
        # 3. COLISÕES PROJÉTIL ↔ JOGADOR (AABB)
        # ─────────────────────────────────────────────────────────────────
        for proj in projectiles:
            if proj.pid in to_destroy:
                continue  # já será removido, não processa

            for p in list(players.values()):
                if p.pid == proj.owner_id:
                    continue  # projétil não acerta quem atirou

                if _aabb(proj.x, proj.y, proj.width, proj.height,
                         p.x,    p.y,    PLAYER_W,   PLAYER_H):
                    # ── Acertou! ─────────────────────────────────────────
                    p.hp -= PROJ_DAMAGE
                    to_destroy.add(proj.pid)
                    print(f"[HIT] {proj.owner_id[:8]} → {p.pid[:8]} "
                          f"| HP restante: {max(0, p.hp)}")

                    # ── Morte / Respawn ───────────────────────────────────
                    if p.hp <= 0:
                        print(f"[DEATH] {p.pid[:8]} morreu → respawn")
                        p.hp  = MAX_HP
                        p.x   = _random_spawn_x()
                        p.y   = SPAWN_Y
                        p.dx  = 0.0
                        p.dy  = 0.0
                        p.on_ground = False

                    break  # projétil já colidiu, não verifica outros jogadores

        # Remove projéteis destruídos
        projectiles[:] = [
            proj for proj in projectiles
            if proj.pid not in to_destroy
        ]

        # ─────────────────────────────────────────────────────────────────
        # 4. BROADCAST DO ESTADO PARA TODOS OS CLIENTES
        # ─────────────────────────────────────────────────────────────────
        if players:
            payload      = json.dumps(_build_state())
            dead_players: Set[str] = set()

            for pid, p in list(players.items()):
                try:
                    await p.ws.send_text(payload)
                except Exception:
                    # Conexão morreu sem disparar WebSocketDisconnect
                    dead_players.add(pid)

            for pid in dead_players:
                players.pop(pid, None)
                print(f"[-] Jogador {pid[:8]} removido (conexão morta no broadcast)")

        # ─────────────────────────────────────────────────────────────────
        # 5. CONTROLE DE TEMPO — mantém o alvo de 60 fps
        # ─────────────────────────────────────────────────────────────────
        elapsed = time.monotonic() - tick_start
        sleep   = TICK_RATE - elapsed
        await asyncio.sleep(max(0.0, sleep))


def _build_state() -> dict:
    """
    Serializa o estado atual do mundo em um dicionário compatível com o
    formato esperado pelo frontend:

        {
          "players": {
            "<id>": {"x", "y", "color", "hp", "max_hp"}
          },
          "projectiles": [
            {"x", "y", "color", "width", "height"}
          ]
        }
    """
    return {
        "players": {
            pid: {
                "x":      round(p.x, 2),
                "y":      round(p.y, 2),
                "color":  p.color,
                "hp":     max(0, p.hp),
                "max_hp": p.max_hp,
            }
            for pid, p in players.items()
        },
        "projectiles": [
            {
                "x":      round(proj.x, 2),
                "y":      round(proj.y, 2),
                "color":  proj.color,
                "width":  proj.width,
                "height": proj.height,
            }
            for proj in projectiles
        ],
    }


# ════════════════════════════════════════════════════════════════════════
# APLICAÇÃO FASTAPI — lifespan (startup / shutdown)
# ════════════════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gerencia o ciclo de vida da aplicação: inicia o game loop no startup."""
    task = asyncio.create_task(game_loop())
    print("=" * 60)
    print("  Square Battle Arena — Servidor Iniciado")
    print(f"  WebSocket : ws://localhost:8000/ws")
    print(f"  Tick Rate : ~60 fps  |  Arena: {CANVAS_W}x{CANVAS_H}px")
    print("=" * 60)
    yield
    # Shutdown: cancela o game loop graciosamente
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        print("[SERVER] Game loop encerrado.")


app = FastAPI(title="Square Battle Arena", lifespan=lifespan)

# Permite que o frontend (qualquer origem) se conecte sem bloqueio de CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ════════════════════════════════════════════════════════════════════════
# ENDPOINT DE SAÚDE — usado pelo healthcheck do Docker
# ════════════════════════════════════════════════════════════════════════

@app.get("/health")
def health_check():
    """Retorna 200 OK para sinalizar que o servidor está operacional."""
    return {"status": "ok", "players": len(players)}


# ════════════════════════════════════════════════════════════════════════
# ENDPOINT WEBSOCKET  —  /ws
# ════════════════════════════════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """
    Gerencia o ciclo de vida de um cliente WebSocket:
      1. Aceita a conexão e cria o jogador.
      2. Fica em loop aguardando mensagens de input.
      3. Ao desconectar, remove o jogador do estado global.
    """
    await ws.accept()

    # Cria o objeto do jogador e registra no estado global
    pid    = str(uuid.uuid4())
    color  = _pick_color()
    player = Player(
        pid   = pid,
        ws    = ws,
        x     = _random_spawn_x(),
        y     = SPAWN_Y,
        color = color,
    )
    players[pid] = player
    print(f"[+] Jogador {pid[:8]} conectado | Cor: {color} | Total: {len(players)}")

    try:
        # Loop de recepção de inputs
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)

                # Só processa mensagens do tipo "input"
                if msg.get("type") == "input" and pid in players:
                    recv_keys: dict = msg.get("keys", {})
                    # Atualiza apenas as teclas conhecidas para evitar injeção
                    for key in ("left", "right", "jump", "shoot"):
                        if key in recv_keys:
                            players[pid].keys[key] = bool(recv_keys[key])

            except (json.JSONDecodeError, KeyError, TypeError):
                # Ignora mensagens malformadas silenciosamente
                pass

    except WebSocketDisconnect:
        # Cliente fechou a aba / perdeu conexão normalmente
        pass

    finally:
        # Garante a remoção do jogador independentemente da causa da saída
        players.pop(pid, None)
        print(f"[-] Jogador {pid[:8]} desconectado | Total: {len(players)}")


# ════════════════════════════════════════════════════════════════════════
# ENTRYPOINT DIRETO  —  python server.py
# ════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    uvicorn.run(
        "server:app",
        host      = "0.0.0.0",
        port      = 8000,
        log_level = "info",
    )
