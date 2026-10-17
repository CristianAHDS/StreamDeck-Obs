"""
OBS Deck: transforma o navegador de qualquer tablet (inclusive iPad antigo)
num "Stream Deck" para o OBS.

O iPad abre uma página simples servida por este script; o script conversa com o
OBS pelo WebSocket embutido (OBS 28 ou mais novo). Não precisa instalar nada
além do Python 3.

Uso:
    python obs_deck.py --senha SENHA_DO_WEBSOCKET

ou coloque a senha num config.json (veja config.exemplo.json) e rode só
"python obs_deck.py". Depois abra no iPad o endereço que aparece no terminal
(ex.: http://192.168.0.10:8000).
"""

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")  # fica fora do git: é onde mora a senha
DEFAULTS = {
    "senha": "",            # OBS > Ferramentas > Configurações do servidor WebSocket
    "obs_host": "localhost",
    "obs_porta": 4455,
    "porta": 8000,          # porta da página que o iPad abre
    "audio": [],            # fontes de áudio do deck; vazio = detectar sozinho
}
AUDIO_KINDS = ("wasapi", "coreaudio", "pulse", "alsa", "jack", "audio")
CLOSE_REASONS = {
    4009: "senha do WebSocket incorreta (confira o config.json ou --senha)",
    4010: "versão do WebSocket do OBS incompatível (use OBS 28 ou mais novo)",
}


class WebSocket:
    """Cliente WebSocket mínimo (RFC 6455), só o necessário para falar com o OBS."""

    def __init__(self, host, port, timeout=5):
        self.sock = socket.create_connection((host, port), timeout)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            "GET / HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (host, port, key)).encode())
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            self.sock.close()
            raise ConnectionError("o OBS recusou a conexão (%s)" % status.decode(errors="replace"))

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("o OBS fechou a conexão")
        self.buf += chunk

    def _read(self, n):
        while len(self.buf) < n:
            self._fill()
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def _send_frame(self, opcode, payload):
        n = len(payload)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def send(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self):
        message = b""
        while True:
            b1, b2 = self._read(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:  # close
                code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else 0
                raise ConnectionError(CLOSE_REASONS.get(code, "o OBS fechou a conexão (código %d)" % code))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue
            message += data
            if b1 & 0x80:
                return message.decode("utf-8")

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        self.sock.close()


def b64sha256(text):
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()


class OBS:
    """Conexão com o obs-websocket v5. Reconecta sozinho se o OBS fechar e abrir de novo."""

    def __init__(self, host, port, password, audio_inputs):
        self.host, self.port, self.password = host, port, password
        self.fixed_audio = list(audio_inputs)
        self.audio_inputs = list(audio_inputs)
        self.audio_checked = 0.0
        self.lock = threading.Lock()
        self.ws = None
        self.next_id = 0
        self.last_attempt = 0.0
        self.error = "conectando..."

    def _connect(self):
        ws = WebSocket(self.host, self.port)
        try:
            hello = json.loads(ws.recv())["d"]
            identify = {"rpcVersion": 1, "eventSubscriptions": 0}
            auth = hello.get("authentication")
            if auth:
                if not self.password:
                    raise ConnectionError("o OBS pede senha: coloque-a no config.json ou use --senha")
                secret = b64sha256(self.password + auth["salt"])
                identify["authentication"] = b64sha256(secret + auth["challenge"])
            ws.send(json.dumps({"op": 1, "d": identify}))
            if json.loads(ws.recv()).get("op") != 2:
                raise ConnectionError("resposta inesperada do OBS")
        except BaseException:
            ws.close()
            raise
        self.ws = ws
        self.audio_checked = 0.0

    def batch(self, requests):
        """Envia vários pedidos numa ida só. Devolve os resultados na mesma ordem."""
        with self.lock:
            if self.ws is None:
                if time.time() - self.last_attempt < 2:
                    raise ConnectionError(self.error)
                self.last_attempt = time.time()
                try:
                    self._connect()
                except ConnectionRefusedError:
                    self.error = ("OBS não encontrado em %s:%d. O OBS está aberto e o servidor "
                                  "WebSocket ativado?" % (self.host, self.port))
                    raise ConnectionError(self.error)
                except (OSError, ValueError, KeyError) as e:
                    self.error = str(e) or e.__class__.__name__
                    raise ConnectionError(self.error)
            self.next_id += 1
            request_id = str(self.next_id)
            payload = []
            for request_type, data in requests:
                item = {"requestType": request_type}
                if data is not None:
                    item["requestData"] = data
                payload.append(item)
            try:
                self.ws.send(json.dumps({"op": 8, "d": {"requestId": request_id, "requests": payload}}))
                while True:
                    msg = json.loads(self.ws.recv())
                    if msg.get("op") == 9 and msg["d"].get("requestId") == request_id:
                        return msg["d"]["results"]
            except (OSError, ValueError):
                self.ws.close()
                self.ws = None
                self.error = "conexão com o OBS perdida, tentando de novo..."
                raise ConnectionError(self.error)

    def _refresh_audio_inputs(self):
        if self.fixed_audio or time.time() - self.audio_checked < 10:
            return
        special, inputs = self.batch([("GetSpecialInputs", None), ("GetInputList", None)])
        special = special.get("responseData") or {}
        names = [special[k] for k in ("mic1", "mic2", "mic3", "mic4", "desktop1", "desktop2") if special.get(k)]
        for item in (inputs.get("responseData") or {}).get("inputs", []):
            kind = item.get("unversionedInputKind") or item.get("inputKind") or ""
            if any(k in kind for k in AUDIO_KINDS) and item["inputName"] not in names:
                names.append(item["inputName"])
        self.audio_inputs = names
        self.audio_checked = time.time()

    def state(self):
        self._refresh_audio_inputs()
        audio_names = list(self.audio_inputs)
        results = self.batch(
            [("GetSceneList", None), ("GetStreamStatus", None), ("GetRecordStatus", None)]
            + [("GetInputMute", {"inputName": name}) for name in audio_names])
        scenes, stream, record = [r.get("responseData") or {} for r in results[:3]]
        audio = [{"name": name, "muted": bool(r["responseData"]["inputMuted"])}
                 for name, r in zip(audio_names, results[3:]) if r["requestStatus"]["result"]]
        return {
            "connected": True,
            # O OBS devolve as cenas de baixo para cima; invertemos para ficar igual à lista do OBS.
            "scenes": [s["sceneName"] for s in reversed(scenes.get("scenes", []))],
            "currentScene": scenes.get("currentProgramSceneName"),
            "streaming": bool(stream.get("outputActive")),
            "streamTime": (stream.get("outputTimecode") or "").split(".")[0],
            "recording": bool(record.get("outputActive")),
            "recordPaused": bool(record.get("outputPaused")),
            "recordTime": (record.get("outputTimecode") or "").split(".")[0],
            "audio": audio,
        }

    def action(self, kind, name=None):
        """Executa um botão. Devolve a mensagem de erro do OBS, ou None se deu certo."""
        if kind == "scene":
            request = ("SetCurrentProgramScene", {"sceneName": name})
        elif kind == "mute":
            request = ("ToggleInputMute", {"inputName": name})
        elif kind == "stream":
            request = ("ToggleStream", None)
        elif kind == "record":
            request = ("ToggleRecord", None)
        elif kind == "pause":
            request = ("ToggleRecordPause", None)
        else:
            raise ValueError("ação desconhecida: %s" % kind)
        status = self.batch([request])[0]["requestStatus"]
        if not status["result"]:
            return status.get("comment") or "o OBS recusou o comando (código %s)" % status.get("code")
        return None


class Handler(BaseHTTPRequestHandler):
    obs = None  # definido em main()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "deck.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(self._state())
        else:
            self._send(404, b"Not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return self._send(404, b"Not found", "text/plain")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            message = self.obs.action(path[len("/api/"):], body.get("name"))
        except ConnectionError as e:
            return self._json({"connected": False, "error": str(e)})
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        state = self._state()
        if message:
            state["message"] = message
        self._json(state)

    def _state(self):
        try:
            return self.obs.state()
        except ConnectionError as e:
            return {"connected": False, "error": str(e)}

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # a página consulta o estado toda hora; não poluir o terminal


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # não envia nada, só descobre a interface de rede
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def load_config():
    """Padrões do código, sobrescritos pelo config.json se ele existir."""
    config = dict(DEFAULTS)
    if os.path.exists(CONFIG_FILE):
        try:
            # utf-8-sig: aceita o arquivo salvo pelo Bloco de Notas (com BOM)
            with open(CONFIG_FILE, encoding="utf-8-sig") as f:
                config.update(json.load(f))
        except ValueError as e:
            raise SystemExit("config.json inválido: %s" % e)
    return config


def main():
    config = load_config()
    parser = argparse.ArgumentParser(description="Stream Deck para o OBS no navegador (funciona em iPad antigo).")
    parser.add_argument("--senha", default=config["senha"], help="senha do servidor WebSocket do OBS")
    parser.add_argument("--obs-host", default=config["obs_host"], help="PC onde o OBS roda (padrão: localhost)")
    parser.add_argument("--obs-porta", type=int, default=config["obs_porta"],
                        help="porta do WebSocket do OBS (padrão: 4455)")
    parser.add_argument("--porta", type=int, default=config["porta"], help="porta da página do deck (padrão: 8000)")
    parser.add_argument("--audio", action="append", default=list(config["audio"]), metavar="NOME",
                        help="fonte de áudio a mostrar (pode repetir); sem isso, detecta sozinho")
    args = parser.parse_args()

    Handler.obs = OBS(args.obs_host, args.obs_porta, args.senha, args.audio)
    server = ThreadingHTTPServer(("0.0.0.0", args.porta), Handler)
    print("OBS Deck rodando. No iPad, abra no Safari:")
    print("    http://%s:%d" % (lan_ip(), args.porta))
    try:
        state = Handler.obs.state()
        print("Conectado ao OBS: %d cenas, %d fontes de áudio." % (len(state["scenes"]), len(state["audio"])))
    except ConnectionError as e:
        print("Aviso: %s. Vou continuar tentando sozinho." % e)
    print("Ctrl+C para sair.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
