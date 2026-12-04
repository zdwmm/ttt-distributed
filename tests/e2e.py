"""Run the local WebSocket game through its real command-line clients."""

from collections import deque
from contextlib import ExitStack
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
import traceback


ROOT = Path(__file__).resolve().parents[1]
PORT = "8899"
WAITING = "等待第二位玩家连接。"
COUNTDOWN = "5 秒后自动开始新一局"
EMPTY_BOARD = ("...", "...", "...")
WINNING_BOARD = ("XXX", "OO.", "...")


class Process:
    def __init__(self, name, module, *args):
        self.name = name
        self.output = Queue()
        self.recent = deque(maxlen=40)
        self.process = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-m", module, *args],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        self.reader = Thread(target=self.read_output, daemon=True)
        self.reader.start()

    def read_output(self):
        try:
            for line in self.process.stdout:
                line = line.rstrip("\r\n")
                self.recent.append(line)
                self.output.put(line)
        finally:
            self.output.put(None)

    def expect(self, expected, timeout=10, *, contains=False):
        deadline = monotonic() + timeout
        preceding = []
        while True:
            try:
                line = self.output.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                raise AssertionError(f"{self.name} did not print {expected!r}") from None
            if line is None:
                raise AssertionError(f"{self.name} exited while waiting for {expected!r}")
            if line == expected or (contains and expected in line):
                return preceding
            preceding.append(line)
            if monotonic() >= deadline:
                raise AssertionError(f"{self.name} did not print {expected!r}")

    def move(self, row, col):
        self.process.stdin.write(f"{row} {col}\n")
        self.process.stdin.flush()

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        self.reader.join(timeout=5)
        self.process.stdin.close()
        self.process.stdout.close()


class Match:
    def __init__(self, directory, cleanup):
        self.directory = Path(directory)
        self.cleanup = cleanup
        self.processes = []

    def launch(self, name, module, *args):
        process = Process(name, module, *args)
        self.processes.append(process)
        self.cleanup.callback(process.close)
        return process

    def client(self, session):
        return self.launch(
            session, "client", "--port", PORT,
            "--session-file", str(self.directory / f"{session}.session"),
        )

    def start(self):
        self.server = self.launch(
            "server", "server", "--host", "127.0.0.1", "--port", PORT,
            "--log-file", str(self.directory / "server.log"),
        )
        self.server.expect(f"服务端正在监听 127.0.0.1:{PORT}，等待玩家连接。")
        self.x = self.client("X")
        self.x.expect(WAITING)
        self.o = self.client("O")
        opening(self.x, "X")
        opening(self.o, "O")

    def play(self, mark, row, col, board, status):
        (self.x if mark == "X" else self.o).move(row, col)
        last = f"最近一步：{mark} 下在第 {row} 行、第 {col} 列"
        return [expect_board(client, identity, board, last, status)
                for client, identity in ((self.x, "X"), (self.o, "O"))]

    def finish(self):
        self.play("X", 1, 1, ("X..", "...", "..."), "当前轮到 O")
        self.play("O", 2, 1, ("X..", "O..", "..."), "当前轮到 X")
        self.play("X", 1, 2, ("XX.", "O..", "..."), "当前轮到 O")
        self.play("O", 2, 2, ("XX.", "OO.", "..."), "当前轮到 X")
        final_move = monotonic()
        self.play("X", 1, 3, WINNING_BOARD, "终局：X 获胜。")
        self.x.expect(COUNTDOWN)
        self.o.expect(COUNTDOWN)
        return final_move


def expect_board(client, mark, board, last, status):
    expected = ["    1 2 3"]
    expected.extend(f" {row}  {' '.join(cells)}" for row, cells in enumerate(board, 1))
    expected.extend((f"你执 {mark}", last))
    preceding = client.expect(status)
    assert preceding[-len(expected):] == expected, (expected, preceding)
    return preceding[:-len(expected)]


def opening(client, mark, status="当前轮到 X"):
    expect_board(client, mark, EMPTY_BOARD, "最近一步：暂无", status)


def automatic_start(match):
    match.play("X", 1, 1, ("X..", "...", "..."), "当前轮到 O")


def wrong_turn(match):
    match.o.move(1, 1)
    error = "落子被拒绝：还没轮到你。"
    match.o.expect(error)
    x_output, _ = match.play("X", 1, 1, ("X..", "...", "..."), "当前轮到 O")
    assert all(not line.startswith("落子被拒绝：") for line in x_output), x_output


def occupied_cell(match):
    match.play("X", 1, 1, ("X..", "...", "..."), "当前轮到 O")
    match.o.move(1, 1)
    match.o.expect("落子被拒绝：这个格子已被占用。")
    match.play("O", 2, 2, ("X..", ".O.", "..."), "当前轮到 X")


def reconnect(match):
    board = ("X..", "...", "...")
    match.play("X", 1, 1, board, "当前轮到 O")
    match.o.close()
    match.server.expect('"event": "grace_started", "mark": "O"', contains=True)
    match.o = match.client("O")
    expect_board(match.o, "O", board, "最近一步：X 下在第 1 行、第 1 列", "当前轮到 O")
    match.play("O", 2, 2, ("X..", ".O.", "..."), "当前轮到 X")


def consecutive_games(match):
    final_move = match.finish()
    opening(match.x, "X")
    opening(match.o, "O")
    assert monotonic() - final_move >= 5, "game reset before five seconds"
    match.finish()


def replacement_after_game(match):
    match.finish()
    match.x.close()
    opening(match.o, "O", WAITING)
    match.x = match.client("replacement")
    opening(match.x, "X")
    opening(match.o, "O")


def main():
    cases = (
        ("automatic start and X goes first", automatic_start),
        ("wrong turn is rejected only for the sender", wrong_turn),
        ("occupied cell is rejected", occupied_cell),
        ("both clients see the winning board", Match.finish),
        ("reconnecting with the same session restores identity and board", reconnect),
        ("two games run on the same server and clients", consecutive_games),
        ("remaining player can start a game with a replacement", replacement_after_game),
    )
    failed = False
    for name, check in cases:
        with TemporaryDirectory(dir=ROOT) as directory, ExitStack() as cleanup:
            match = Match(directory, cleanup)
            try:
                match.start()
                check(match)
                cleanup.close()
            except Exception:
                failed = True
                print(f"FAIL {name}", flush=True)
                traceback.print_exc(file=sys.stdout)
                for process in match.processes:
                    print(f"--- {process.name} recent output ---")
                    print("\n".join(process.recent.copy()))
            else:
                print(f"PASS {name}", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
