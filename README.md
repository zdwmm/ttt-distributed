# 分布式井字棋

使用 Python 3.11 或更新版本，唯一的第三方依赖是 `websockets`。服务端维护棋盘和回合状态，客户端通过 WebSocket 发送落子并实时显示服务端广播。每条 WebSocket 消息包含一个 JSON 对象。

## 本地运行

> 命令里的 `python` 指 Windows 的写法；Linux / macOS 请换成 `python3`。

在项目根目录安装依赖，在三个终端中使用同一个 Python 环境。

```sh
python -m pip install "websockets>=14"
```

1. 终端一运行 `python -m server`。默认监听 `0.0.0.0:8765`。
2. 终端二运行 `python -m client`，先连接的玩家执 X。
3. 终端三运行 `python -m client --session-file .ttt_session_o`，后连接的玩家执 O。两人连上后，X 先手。

客户端默认连接 `ws://127.0.0.1:8765`，首次运行会生成 UUID 并保存到 `~/.ttt_session` 或 `--session-file` 指定的文件。同一台机器运行两个客户端时，为两名玩家使用不同的令牌文件。恢复身份时继续使用原来的文件。

每次输入 `行 列` 后按回车。行号从上到下，列号从左到右，均为 1 到 3。例如 `2 3` 表示第 2 行第 3 列。

## 演示连续开局

按本地步骤连接两个客户端，依次输入 X `1 1`、O `2 1`、X `1 2`、O `2 2`、X `1 3`。两端显示 X 获胜和「5 秒后自动开始新一局」。保持两个客户端运行，5 秒后两端显示空棋盘，玩家继续执原来的棋子，由 X 开始下一局。

也可以在终局提示出现后退出一方。棋盘清空后，留下的一方会进入等待状态，另一名玩家连接后即可开局。

## 端到端测试与日志

安装依赖后，在项目根目录运行 `python -m tests.e2e`。测试通过子进程运行真实服务端和客户端，使用端口 `8899`，逐项打印 `PASS` 或 `FAIL`。失败时会打印各进程最近的输出。

服务端将结构化事件以逐行 JSON 同时写入 stderr 和当前目录下的 `server.log`。可运行 `python -m server --log-file match.log` 指定日志文件。

## 连接公网服务

**注意：云主机是 Linux，命令是 `python3`，不是 `python`**（Windows 上才是 `python`）。

在云主机上：

```sh
cd /data/workspace/ttt-distributed
python3 -m pip install --break-system-packages "websockets>=14"   # 首次
python3 -m server --port 8765
```

要让它断开终端后继续运行：

```sh
cd /data/workspace/ttt-distributed
nohup python3 -m server --port 8765 > /tmp/ttt_server.log 2>&1 &
```

让启用 TLS 的反向代理将 WebSocket 请求转发到服务端的 8765 端口，并保留 WebSocket 升级头 `Upgrade` 和 `Connection`。InstaBox 的端口发布已经自动做了这件事，发布后即可用 `wss://<端口>-<机器ID>.instabox.tech` 访问。

在本地连接：

```sh
python -m client --url wss://8765-agq3a2qbafk3owftitde462q3y.instabox.tech --session-file p1.txt
```

> 公网链路的握手实测约 6–7 秒（TLS + 反向代理），因此客户端的 `open_timeout` 必须放宽到 20 秒。本机连接时 2 秒就够，但跨公网会一直超时重连——这是本地能跑、上云就废的典型原因。

## 演示断线重连

1. 按本地步骤连接两名玩家，让 X 落子。保持服务端和 X 运行，在 O 的终端按 Ctrl+C。
2. 在 30 秒内重新运行 `python -m client --session-file .ttt_session_o`。确认仍然执 O，立即显示 X 已下的棋子、最近一步，以及当前轮到 O。让 O 落子，确认双方继续原局。
3. 再次退出 O 并等待超过 30 秒。确认 X 收到「对手掉线，对局结束」。此时用原令牌重新连接也会收到对局结束提示。
4. 若要观察自动重试，可在两台机器上运行客户端和服务端，短暂断开其中一台客户端机器的网络，保持客户端进程运行。看到「连接中断，正在重连…」后恢复网络，确认客户端保留身份并显示当前棋盘。客户端按指数退避最多重试 5 次，服务端从检测到断线时开始计时。

## 手工验收

1. 先连接 X，确认客户端提示等待第二位玩家。连接 O 后，确认两端显示空棋盘、各自棋子、当前轮到 X，最近一步显示为暂无。
2. O 先输入 `1 1`，再由 X 输入 `0 1`。确认每次只有输入的一端收到拒绝原因，两端棋盘和回合保持原样。
3. X 输入 `1 1`。O 端无需按回车即可看到 X 的落子、最近一步和轮到 O 的提示。O 再输入 `1 1`，确认只有 O 端收到格子已被占用的提示，仍轮到 O。
4. 依序输入 O `2 1`、X `1 2`、O `2 2`、X `1 3`。确认两端立即显示同一张终局棋盘、最近一步和 X 获胜，O 端无需按回车即可看到终局。5 秒后确认两端清空棋盘，并显示轮到 X。
