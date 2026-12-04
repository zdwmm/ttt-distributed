import argparse
import asyncio
import json
import logging
from dataclasses import dataclass

from websockets.asyncio.server import ServerConnection, broadcast, serve
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from shared.protocol import DEFAULT_PORT, decode_message, encode_message


RECONNECT_GRACE = 30
RESET_DELAY = 5
DISCONNECT_REASON = "对手掉线，对局结束"
WINNING_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)
logger = logging.getLogger("ttt.server")


class EventFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "time": self.formatTime(record),
            "level": record.levelname,
            "event": record.getMessage(),
            **record.fields,
        }, ensure_ascii=False)


def log_event(event, **fields):
    logger.info(event, extra={"fields": fields})


@dataclass
class Player:
    mark: str
    peer: ServerConnection | None = None
    timeout: asyncio.TimerHandle | None = None


class Game:
    def __init__(self):
        self.players = {}
        self.board = [None] * 9
        self.turn = "X"
        self.last_move = None
        self.result = None
        self.started = False

    async def connect(self, peer):
        player = None
        connection = str(peer.id)
        log_event("connection_opened", connection=connection)
        try:
            try:
                message = decode_message(await asyncio.wait_for(peer.recv(), timeout=15))
            except (ValueError, RecursionError, asyncio.TimeoutError):
                message = {}
            token = message.get("token")
            if message.get("type") != "join" or not isinstance(token, str) or not token.strip():
                await self.reject_join(peer, "请先发送带有会话令牌的 join 消息。")
                return

            player = self.players.get(token)
            resuming = player is not None
            if player is None:
                if self.started or len(self.players) == 2:
                    await self.reject_join(peer, "服务器已有一局对局。")
                    return
                marks = {other.mark for other in self.players.values()}
                player = self.players[token] = Player("O" if "X" in marks else "X")
            if self.result == "aborted":
                await self.reject_join(peer, DISCONNECT_REASON)
                return

            previous = player.peer
            log_event("join", connection=connection, mark=player.mark,
                      outcome="resumed" if resuming else "new")
            self.join(player, peer, resuming)
            if previous is not None:
                broadcast([previous], encode_message({
                    "type": "closed", "reason": "会话已在另一连接中恢复。",
                }))
                await previous.close()
            async for data in peer:
                if player.peer is not peer:
                    break
                try:
                    message = decode_message(data)
                except (ValueError, RecursionError):
                    await self.send(peer, "error", reason="消息必须是 UTF-8 编码的 JSON 对象。")
                    continue
                await self.handle_message(peer, player.mark, message)
        except ConnectionClosed:
            pass
        finally:
            if player is not None and player.peer is peer:
                self.disconnect(token, player)
            log_event("connection_closed", connection=connection)

    async def reject_join(self, peer, reason):
        log_event("join", connection=str(peer.id), outcome="rejected", reason=reason)
        await self.send(peer, "closed", reason=reason)

    def join(self, player, peer, resuming):
        if player.timeout is not None:
            player.timeout.cancel()
            player.timeout = None
        player.peer = peer

        starting = not self.started and len(self.online_peers()) == 2
        waiting = not (self.started or starting)
        # Queue welcome and state in order without yielding between the two.
        broadcast([peer], encode_message({
            "type": "welcome", "mark": player.mark, "waiting": waiting and not resuming,
        }))
        if starting:
            self.started = True
            self.broadcast_state()
        elif self.started or resuming:
            self.broadcast_state([peer])

    def disconnect(self, token, player):
        player.peer = None
        if self.result is None:
            player.timeout = asyncio.get_running_loop().call_later(
                RECONNECT_GRACE, self.expire, token,
            )
            log_event("grace_started", mark=player.mark, seconds=RECONNECT_GRACE)

    def expire(self, token):
        player = self.players[token]
        player.timeout = None
        log_event("grace_expired", mark=player.mark)
        if not self.started:
            del self.players[token]
        elif self.result is None:
            self.result = "aborted"
            self.turn = None
            log_event("game_finished", result=self.result, board=self.board, reason=DISCONNECT_REASON)
            broadcast(self.online_peers(), encode_message({"type": "closed", "reason": DISCONNECT_REASON}))
            # 掉线终止的对局同样要回到等待态，否则服务器会卡在“已有一局”而拒绝新玩家。
            self.reset()

    async def send(self, peer, kind, **fields):
        await peer.send(encode_message({"type": kind, **fields}))

    async def handle_message(self, peer, mark, message):
        if message.get("type") != "move":
            await self.send(peer, "error", reason="无法识别的消息类型。")
            return

        row, col = message.get("row"), message.get("col")
        if self.result is not None:
            await self.reject_move(peer, mark, row, col, "对局已结束。")
        elif not self.started:
            await self.reject_move(peer, mark, row, col, "请等待第二位玩家连接。")
        elif self.turn != mark:
            await self.reject_move(peer, mark, row, col, "还没轮到你。")
        else:
            await self.place(peer, mark, row, col)

    async def reject_move(self, peer, mark, row, col, reason):
        log_event(
            "move", mark=mark, row=row if type(row) is int else None,
            col=col if type(col) is int else None, accepted=False, reason=reason,
        )
        await self.send(peer, "error", reason=reason)

    async def place(self, peer, mark, row, col):
        if type(row) is not int or type(col) is not int or not (1 <= row <= 3 and 1 <= col <= 3):
            await self.reject_move(peer, mark, row, col, "请输入两个 1 到 3 的整数坐标，例如 2 3。")
            return

        index = (row - 1) * 3 + col - 1
        if self.board[index] is not None:
            await self.reject_move(peer, mark, row, col, "这个格子已被占用。")
            return

        self.board[index] = mark
        self.last_move = {"mark": mark, "row": row, "col": col}
        if any(self.board[a] == self.board[b] == self.board[c] == mark for a, b, c in WINNING_LINES):
            self.result = mark
        elif None not in self.board:
            self.result = "draw"

        self.turn = None if self.result else ("O" if mark == "X" else "X")
        log_event("move", mark=mark, row=row, col=col, accepted=True)
        if self.result is not None:
            log_event("game_finished", result=self.result, board=self.board)
            asyncio.get_running_loop().call_later(RESET_DELAY, self.reset)
        self.broadcast_state()

    def reset(self):
        peers = self.online_peers()
        for token, player in list(self.players.items()):
            if player.peer not in peers and player.timeout is None:
                # A departure after the final move frees the seat for the next game.
                player.peer = None
                del self.players[token]

        self.board = [None] * 9
        self.turn = "X"
        self.last_move = None
        self.result = None
        self.started = len(peers) == 2
        log_event("game_reset", online_players=len(peers))
        self.broadcast_state(peers)

    def online_peers(self):
        return [
            player.peer for player in self.players.values()
            if player.peer is not None and player.peer.state is State.OPEN
        ]

    def broadcast_state(self, peers=None):
        if peers is None:
            peers = self.online_peers()
        message = {
            "type": "state", "board": self.board, "turn": self.turn,
            "last_move": self.last_move, "result": self.result,
        }
        if not self.started:
            message.update(turn=None, waiting=True)
        broadcast(peers, encode_message(message))

    async def run(self, host, port):
        async with serve(self.connect, host, port, ping_interval=20, ping_timeout=20, close_timeout=5) as listener:
            print(f"服务端正在监听 {host}:{listener.sockets[0].getsockname()[1]}，等待玩家连接。", flush=True)
            await listener.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="井字棋服务端")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--log-file", default="server.log")
    args = parser.parse_args()
    logger.setLevel(logging.INFO)
    for handler in (logging.StreamHandler(), logging.FileHandler(args.log_file, encoding="utf-8")):
        handler.setFormatter(EventFormatter())
        logger.addHandler(handler)
    asyncio.run(Game().run(args.host, args.port))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
