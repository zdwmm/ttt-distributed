import argparse
import asyncio
import os
import sys
from contextlib import suppress
from pathlib import Path
from threading import Thread
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from shared.protocol import DEFAULT_HOST, DEFAULT_PORT, decode_message, encode_message


RETRY_DELAYS = (0.5, 1, 2, 4, 8)


def load_session_token(path):
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        token = str(uuid4())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as session:
            session.write(token + "\n")
    if not token:
        raise ValueError(f"会话令牌文件为空：{path}")
    return token


async def send_moves(connection, lines):
    try:
        while (line := await lines.get()) is not None:
            try:
                row, col = map(int, line.split())
            except ValueError:
                row = col = None
            await connection.send(encode_message({"type": "move", "row": row, "col": col}))
        await connection.close()
    except ConnectionClosed:
        pass


def read_input(loop, submit):
    # A raw read may stay blocked while the main thread displays the result and exits.
    pending = b""
    try:
        while data := os.read(sys.stdin.fileno(), 4096):
            *lines, pending = (pending + data).split(b"\n")
            for line in lines:
                loop.call_soon_threadsafe(submit, line)
        if pending:
            loop.call_soon_threadsafe(submit, pending)
        loop.call_soon_threadsafe(submit, None)
    except (OSError, RuntimeError):
        pass


def display_state(message, mark):
    board = [cell or "." for cell in message["board"]]
    lines = ["", "    1 2 3"]
    for row in range(3):
        lines.append(f" {row + 1}  {' '.join(board[row * 3:row * 3 + 3])}")
    lines.append(f"你执 {mark}")

    last = message["last_move"]
    if last is None:
        lines.append("最近一步：暂无")
    else:
        lines.append(f"最近一步：{last['mark']} 下在第 {last['row']} 行、第 {last['col']} 列")

    result = message["result"]
    if result == "draw":
        lines.append("终局：平局。")
    elif result:
        lines.append(f"终局：{result} 获胜。")
    elif message.get("waiting"):
        lines.append("等待第二位玩家连接。")
    else:
        lines.append(f"当前轮到 {message['turn']}")
    print("\n".join(lines), flush=True)


async def receive_updates(connection, mark):
    async for data in connection:
        message = decode_message(data)
        kind = message["type"]
        if kind == "state":
            display_state(message, mark)
            if message["result"] is not None:
                return True
        elif kind == "closed":
            print(message["reason"], flush=True)
            return True
        elif kind == "error":
            print(f"落子被拒绝：{message['reason']}", flush=True)
    return False


async def play(url, token):
    loop = asyncio.get_running_loop()
    lines = None
    input_started = False
    input_closed = False

    def submit(line):
        nonlocal input_closed
        if line is None:
            input_closed = True
        if lines is not None:
            lines.put_nowait(line)

    retries = 0
    while not input_closed:
        try:
            async with connect(url, open_timeout=20, close_timeout=5, ping_interval=20, ping_timeout=20) as connection:
                await connection.send(encode_message({"type": "join", "token": token}))
                message = decode_message(await asyncio.wait_for(connection.recv(), timeout=15))
                if message["type"] == "closed":
                    print(message["reason"], flush=True)
                    return
                if message["type"] != "welcome":
                    raise ValueError("服务端未确认加入对局。")

                retries = 0
                mark = message["mark"]
                print(f"你执 {mark}。输入行号和列号，例如 2 3，然后按回车。", flush=True)
                if message["waiting"]:
                    print("等待第二位玩家连接。", flush=True)

                lines = asyncio.Queue()
                if not input_started:
                    Thread(target=read_input, args=(loop, submit), daemon=True).start()
                    input_started = True
                sender = asyncio.create_task(send_moves(connection, lines))
                try:
                    if await receive_updates(connection, mark):
                        return
                finally:
                    lines = None
                    sender.cancel()
                    with suppress(asyncio.CancelledError):
                        await sender
        except (ConnectionClosed, InvalidHandshake, OSError, asyncio.TimeoutError):
            pass

        if input_closed:
            return
        if retries == 0:
            print("连接中断，正在重连…", flush=True)
        if retries == len(RETRY_DELAYS):
            raise ConnectionError("重连失败，已达到最大重试次数。")
        await asyncio.sleep(RETRY_DELAYS[retries])
        retries += 1


def main():
    parser = argparse.ArgumentParser(description="井字棋客户端")
    parser.add_argument("--url", help=f"WebSocket 地址，默认为 ws://{DEFAULT_HOST}:{DEFAULT_PORT}")
    parser.add_argument("--host", default=DEFAULT_HOST, help="未指定 --url 时使用的主机")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="未指定 --url 时使用的端口")
    parser.add_argument("--session-file", type=Path, default=Path("~/.ttt_session"), help="会话令牌文件")
    args = parser.parse_args()
    try:
        token = load_session_token(args.session_file.expanduser())
        url = args.url or f"ws://{args.host}:{args.port}"
        asyncio.run(play(url, token))
    except (InvalidURI, OSError, ValueError) as error:
        parser.exit(1, f"连接出错：{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
