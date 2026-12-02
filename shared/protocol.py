import json


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def encode_message(message):
    return json.dumps(message, ensure_ascii=False)


def decode_message(data):
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError("消息必须是 JSON 对象")
    return message
