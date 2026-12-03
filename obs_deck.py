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
import binascii
import hashlib
import json
import os
import re
import socket
import struct
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")  # fica fora do git: é onde mora a senha
PERFIS_FILE = os.path.join(HERE, "perfis.json")  # perfis de dispositivo salvos
DEFAULTS = {
    "senha": "",            # OBS > Ferramentas > Configurações do servidor WebSocket
    "obs_host": "localhost",
    "obs_porta": 4455,
    "porta": 8000,          # porta da página que o iPad abre
    "audio": [],            # fontes de áudio do deck; vazio = detectar sozinho
    "neo_cameras": [],      # câmeras controladas via protocolo neo id
}
AUDIO_KINDS = ("wasapi", "coreaudio", "pulse", "alsa", "jack", "audio")
BUTTON_IMAGES_FILE = os.path.join(HERE, "imagens_botoes.json")
BUTTON_IMAGES_LOCK = threading.Lock()
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_REQUEST_BYTES = 12 * 1024 * 1024
MAX_BUTTON_IMAGES = 100
IMAGE_DATA_URL = re.compile(r"\Adata:image/(?:png|jpeg|gif|webp);base64,([A-Za-z0-9+/]+={0,2})\Z")
IMAGE_URL = re.compile(r"\Ahttps?://\S+\Z", re.IGNORECASE)
CLOSE_REASONS = {
    4009: "senha do WebSocket incorreta (confira o config.json ou --senha)",
    4010: "versão do WebSocket do OBS incompatível (use OBS 28 ou mais novo)",
}


def validate_button_images(collection, images, icons=None):
    if not isinstance(collection, str) or not collection.strip() or len(collection) > 200:
        raise ValueError("nome da coleção de cenas inválido")
    if not isinstance(images, dict) or len(images) > MAX_BUTTON_IMAGES:
        raise ValueError("lista de imagens inválida ou com itens demais")
    if icons is not None and not isinstance(icons, dict):
        raise ValueError("lista de ícones inválida")
    for key, image in images.items():
        valid_key = (key in ("control:stream", "control:record", "control:pause")
                     or (isinstance(key, str) and key.startswith(("scene:", "audio:"))
                         and len(key) <= 600))
        if not valid_key or not isinstance(image, str):
            raise ValueError("identificador de botão inválido")
        match = IMAGE_DATA_URL.fullmatch(image)
        if not match:
            if not IMAGE_URL.fullmatch(image):
                raise ValueError("use uma URL de imagem (PNG, JPEG, GIF, WebP) ou imagem em base64")
        else:
            try:
                raw = base64.b64decode(match.group(1), validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("imagem em base64 inválida")
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                raise ValueError("cada imagem deve ter até 2 MiB")
    if icons:
        for key, icon in icons.items():
            if not isinstance(key, str) or not isinstance(icon, str):
                raise ValueError("identificador de ícone inválido")
            if len(key) > 600 or len(icon) > 100:
                raise ValueError("dados de ícone inválidos")
    return collection, images, icons or {}


def normalize_collection_value(value):
    if isinstance(value, dict) and ("images" in value or "icons" in value):
        images = value.get("images", {}) if isinstance(value.get("images"), dict) else {}
        icons = value.get("icons", {}) if isinstance(value.get("icons"), dict) else {}
        return images, icons
    if isinstance(value, dict):
        return value, {}
    return {}, {}


def load_button_image_settings(path=None):
    filename = path or BUTTON_IMAGES_FILE
    try:
        with open(filename, encoding="utf-8-sig") as f:
            settings = json.load(f)
    except FileNotFoundError:
        return {"version": 1, "collections": {}}
    if not isinstance(settings, dict) or not isinstance(settings.get("collections"), dict):
        raise ValueError("imagens_botoes.json tem estrutura inválida")
    return settings


def save_button_images(collection, images, icons=None, path=None):
    collection, images, icons = validate_button_images(collection, images, icons)
    filename = path or BUTTON_IMAGES_FILE
    with BUTTON_IMAGES_LOCK:
        settings = load_button_image_settings(filename)
        collections = settings.setdefault("collections", {})
        collections[collection] = {"images": images, "icons": icons}
        settings["version"] = 1
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="\n", delete=False,
                    dir=os.path.dirname(filename), prefix=".imagens-botoes-") as f:
                temp_path = f.name
                json.dump(settings, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.write("\n")
            os.replace(temp_path, filename)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
    return images, icons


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
        if self.fixed_audio:
            return
        # Sempre tentar atualizar se não há áudios fixos ou se não há áudios detectados
        if self.audio_inputs and time.time() - self.audio_checked < 10:
            return
        try:
            special, inputs = self.batch([("GetSpecialInputs", None), ("GetInputList", None)])
        except ConnectionError:
            return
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
        try:
            results = self.batch(
                [("GetSceneList", None), ("GetStreamStatus", None), ("GetRecordStatus", None),
                 ("GetSceneCollectionList", None)]
                + [("GetInputMute", {"inputName": name}) for name in audio_names]
                + [("GetInputVolume", {"inputName": name}) for name in audio_names])
        except ConnectionError as e:
            print("state: conexão perdida, erro=%s" % str(e))
            return {"connected": False, "error": self.error}
        scenes = results[0].get("responseData") or {}
        stream = results[1].get("responseData") or {}
        record = results[2].get("responseData") or {}
        collection = results[3].get("responseData") or {}
        self._last_scene = scenes.get("currentProgramSceneName")
        self._last_preview_scene = scenes.get("currentPreviewSceneName")
        audio = []
        for i, name in enumerate(audio_names):
            mute_r = results[4 + i * 2]
            vol_r = results[4 + i * 2 + 1]
            muted = False
            volume = 0.0
            if mute_r.get("requestStatus", {}).get("result"):
                muted = bool(mute_r.get("responseData", {}).get("inputMuted"))
            if vol_r.get("requestStatus", {}).get("result"):
                volume = float(vol_r.get("responseData", {}).get("inputVolume", 0))
            audio.append({"name": name, "muted": muted, "volume": volume})
        print("state: connected=True, scenes=%d, audio=%d" % (len(scenes.get("scenes", [])), len(audio)))
        return {
            "connected": True,
            # O OBS devolve as cenas de baixo para cima; invertemos para ficar igual à lista do OBS.
            "scenes": [s["sceneName"] for s in reversed(scenes.get("scenes", []))],
            "currentScene": scenes.get("currentProgramSceneName"),
            "previewScene": scenes.get("currentPreviewSceneName"),
            "sceneCollection": collection.get("currentSceneCollectionName", ""),
            "sceneCollections": collection.get("sceneCollections", []),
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
        elif kind == "preview":
            request = ("SetCurrentPreviewScene", {"sceneName": name})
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
        print("action: kind=%r name=%r request=%r status=%r" % (kind, name, request, status))
        if not status["result"]:
            return status.get("comment") or "o OBS recusou o comando (código %s)" % status.get("code")
        return None

    def _normalize_name(self, name):
        if name is None:
            return ""
        return " ".join(str(name).split()).lower()

    def _find_item_in_list(self, items, source_name):
        target_norm = self._normalize_name(source_name)
        for item in items or []:
            item_name = item.get("sourceName")
            if item_name and self._normalize_name(item_name) == target_norm:
                return item
        return None
    def _toggle_item_in_scene(self, scene_name, source_name):
        """Tenta alternar a visibilidade de source_name em scene_name (direto ou dentro de grupo)."""
        try:
            scene_result = self.batch([("GetSceneItemList", {"sceneName": scene_name})])
        except Exception as e:
            print("toggleVisibility: GetSceneItemList falhou para cena=%r: %s" % (scene_name, str(e)))
            return None, "erro ao listar itens da cena %s: %s" % (scene_name, str(e))

        scene_data = scene_result[0].get("responseData") or {}
        items = scene_data.get("sceneItems") or []
        print("toggleVisibility: cena=%r itens=%d" % (scene_name, len(items)))

        # Mostra todos os nomes de fontes nesta cena para debug
        all_names = [it.get("sourceName") for it in items or [] if it.get("sourceName")]
        print("toggleVisibility: fontes na cena %r: %s" % (scene_name, all_names))

        # Procura direto na cena
        target = self._find_item_in_list(items, source_name)
        if target:
            item_id = int(target.get("sceneItemId"))
            current_enabled = bool(target.get("sceneItemEnabled"))
            print("toggleVisibility: encontrado direto em %r, sceneItemId=%r enabled=%r" % (scene_name, item_id, current_enabled))
            # Tenta SetItemEnabled com sceneItemId como int
            for attempt in range(2):
                if attempt == 0:
                    payload = {
                        "sceneName": scene_name,
                        "sceneItemId": item_id,
                        "sceneItemEnabled": not current_enabled,
                    }
                else:
                    # Tenta com sceneItemId como string (algumas versões do obs-websocket esperam string)
                    payload = {
                        "sceneName": scene_name,
                        "sceneItemId": str(item_id),
                        "sceneItemEnabled": not current_enabled,
                    }
                print("toggleVisibility: tentativa %d com %r" % (attempt + 1, payload))
                try:
                    results = self.batch([("SetSceneItemEnabled", payload)])
                    status = results[0]["requestStatus"]
                except Exception as e:
                    print("toggleVisibility: SetSceneItemEnabled falhou=%s" % str(e))
                    continue
                print("toggleVisibility: SetSceneItemEnabled resultado=%r" % status)
                if status.get("result"):
                    print("toggleVisibility: SetSceneItemEnabled funcionou!")
                    return True, None
                print("toggleVisibility: SetSceneItemEnabled recusado: %s" % status.get("comment"))

        # Procura dentro de grupos
        for item in items:
            item_kind = (item.get("itemKind") or "").lower()
            is_group = item_kind in ("group", "group_scene_item", "source_group") or bool(item.get("isGroup"))
            if not is_group:
                continue
            group_item_id = item.get("sceneItemId")
            group_name = item.get("sourceName") or item.get("groupName") or ""
            print("toggleVisibility: grupo=%r kind=%r id=%r" % (group_name, item_kind, group_item_id))
            try:
                group_result = self.batch([("GetGroupSceneItemList", {
                    "sceneName": scene_name,
                    "groupSceneItemId": group_item_id,
                })])
            except Exception as e:
                print("toggleVisibility: GetGroupSceneItemList falhou=%s" % str(e))
                continue

            group_data = group_result[0].get("responseData") or {}
            group_items = group_data.get("groupSceneItems") or group_data.get("sceneItems") or []
            group_names = [it.get("sourceName") for it in group_items if it.get("sourceName")]
            print("toggleVisibility: fontes no grupo %r: %s" % (group_name, group_names))
            inner_target = self._find_item_in_list(group_items, source_name)
            if inner_target:
                inner_id = int(inner_target.get("sceneItemId"))
                current_enabled = bool(inner_target.get("sceneItemEnabled"))
                print("toggleVisibility: encontrado no grupo %r, inner_id=%r enabled=%r" % (group_name, inner_id, current_enabled))
                for attempt in range(2):
                    if attempt == 0:
                        payload = {
                            "sceneName": scene_name,
                            "groupSceneItemId": group_item_id,
                            "sceneItemId": inner_id,
                            "sceneItemEnabled": not current_enabled,
                        }
                    else:
                        payload = {
                            "sceneName": scene_name,
                            "groupSceneItemId": group_item_id,
                            "sceneItemId": str(inner_id),
                            "sceneItemEnabled": not current_enabled,
                        }
                    print("toggleVisibility: tentativa %d com %r" % (attempt + 1, payload))
                    try:
                        results = self.batch([("SetSceneItemEnabled", payload)])
                        status = results[0]["requestStatus"]
                    except Exception as e:
                        print("toggleVisibility: SetSceneItemEnabled grupo falhou=%s" % str(e))
                        continue
                    print("toggleVisibility: SetSceneItemEnabled grupo resultado=%r" % status)
                    if status.get("result"):
                        print("toggleVisibility: SetSceneItemEnabled grupo funcionou!")
                        return True, None
                    print("toggleVisibility: SetSceneItemEnabled grupo recusado: %s" % status.get("comment"))

        return None, None

    def _find_visibility_in_scene(self, scene_name, source_name):
        """Busca o estado de visibilidade (enabled) de source_name em scene_name (direto ou dentro de grupo).
        Retorna (visible_bool, error_string). visible_bool é None quando não encontrado."""
        try:
            scene_result = self.batch([("GetSceneItemList", {"sceneName": scene_name})])
        except Exception as e:
            print("get_visibility: GetSceneItemList falhou para cena=%r: %s" % (scene_name, str(e)))
            return None, "erro ao listar itens da cena %s: %s" % (scene_name, str(e))

        scene_data = scene_result[0].get("responseData") or {}
        items = scene_data.get("sceneItems") or []

        # Procura direto na cena
        target = self._find_item_in_list(items, source_name)
        if target:
            return bool(target.get("sceneItemEnabled")), None

        # Procura dentro de grupos
        for item in items:
            item_kind = (item.get("itemKind") or "").lower()
            is_group = item_kind in ("group", "group_scene_item", "source_group") or bool(item.get("isGroup"))
            if not is_group:
                continue
            group_item_id = item.get("sceneItemId")
            group_name = item.get("sourceName") or item.get("groupName") or ""
            try:
                group_result = self.batch([("GetGroupSceneItemList", {
                    "sceneName": group_name,
                })])
            except Exception as e:
                print("get_visibility: GetGroupSceneItemList falhou=%s" % str(e))
                continue
            group_data = group_result[0].get("responseData") or {}
            group_items = group_data.get("groupSceneItems") or group_data.get("sceneItems") or []
            inner_target = self._find_item_in_list(group_items, source_name)
            if inner_target:
                return bool(inner_target.get("sceneItemEnabled")), None

        return None, None

    def _toggle_gc_geral(self):
        """Alterna a visibilidade de TODAS as fontes da cena '**GC GERAL'."""
        scene_name = "**GC GERAL"
        print("toggleGCGeral: cena_alvo=%r" % scene_name)
        try:
            scene_result = self.batch([("GetSceneItemList", {"sceneName": scene_name})])
        except Exception as e:
            print("toggleGCGeral: GetSceneItemList falhou para cena=%r: %s" % (scene_name, str(e)))
            return None, "erro ao listar itens da cena %s: %s" % (scene_name, str(e))

        scene_data = scene_result[0].get("responseData") or {}
        items = scene_data.get("sceneItems") or []
        print("toggleGCGeral: cena=%r itens=%d" % (scene_name, len(items)))

        if not items:
            return None, "nenhuma fonte encontrada na cena '%s'" % scene_name

        # Determina estado atual: se qualquer fonte estiver visível, considera ligado
        any_enabled = any(bool(it.get("sceneItemEnabled")) for it in items if it.get("sourceName"))
        new_enabled = not any_enabled
        print("toggleGCGeral: estado_atual_qualquer_visivel=%r novo_estado=%r" % (any_enabled, new_enabled))

        for it in items:
            source_name = it.get("sourceName")
            if not source_name:
                continue
            item_id = int(it.get("sceneItemId"))
            for attempt in range(2):
                if attempt == 0:
                    payload = {
                        "sceneName": scene_name,
                        "sceneItemId": item_id,
                        "sceneItemEnabled": new_enabled,
                    }
                else:
                    payload = {
                        "sceneName": scene_name,
                        "sceneItemId": str(item_id),
                        "sceneItemEnabled": new_enabled,
                    }
                print("toggleGCGeral: tentativa %d com %r" % (attempt + 1, payload))
                try:
                    results = self.batch([("SetSceneItemEnabled", payload)])
                    status = results[0]["requestStatus"]
                except Exception as e:
                    print("toggleGCGeral: SetSceneItemEnabled falhou=%s" % str(e))
                    continue
                print("toggleGCGeral: SetSceneItemEnabled resultado=%r" % status)
                if status.get("result"):
                    break
                print("toggleGCGeral: SetSceneItemEnabled recusado: %s" % status.get("comment"))

        return True, None

    def toggleVisibility(self, sourceName):
        """Alterna a visibilidade (enabled) de uma fonte, procurando em todas as cenas."""
        scene_name = self.state_cache_scene()
        print("toggleVisibility: cena_atual=%r sourceName=%r" % (scene_name, sourceName))
        if not scene_name:
            return "nenhuma cena conhecida ainda; abra o deck para sincronizar com o OBS"

        # Tratamento especial para GC Geral: alterna TODAS as fontes da cena **GC GERAL
        if sourceName == "GC Geral":
            ok, err = self._toggle_gc_geral()
            if ok:
                return None
            if err:
                return err

        # Primeiro tenta na cena atual
        ok, err = self._toggle_item_in_scene(scene_name, sourceName)
        if ok:
            return None
        if err:
            return err

        # Se não encontrou, procura em todas as cenas listadas
        print("toggleVisibility: procurando em todas as cenas...")
        try:
            scenes_result = self.batch([("GetSceneList", None)])
        except Exception as e:
            return "erro ao listar cenas: %s" % str(e)

        scenes_data = scenes_result[0].get("responseData") or {}
        all_scenes = scenes_data.get("scenes") or []
        print("toggleVisibility: total cenas=%d" % len(all_scenes))

        for s in all_scenes:
            s_name = s.get("sceneName")
            if not s_name or s_name == scene_name:
                continue
            print("toggleVisibility: testando cena=%r" % s_name)
            ok, err = self._toggle_item_in_scene(s_name, sourceName)
            if ok:
                return None
            if err:
                return err

        return "fonte '%s' não encontrada em nenhuma cena" % sourceName
    def state_cache_scene(self):
        """Retorna o nome da cena atual do último estado conhecido."""
        return getattr(self, "_last_scene", None)

    def set_scene_collection(self, collection_name):
        """Muda a coleção de cenas ativa no OBS."""
        print("set_scene_collection: coleção=%r" % collection_name)
        try:
            status = self.batch([("SetCurrentSceneCollection", {"sceneCollectionName": collection_name})])[0]["requestStatus"]
        except Exception as e:
            print("set_scene_collection: erro=%s" % str(e))
            return "erro ao mudar coleção: %s" % str(e)
        if not status.get("result"):
            return status.get("comment") or "o OBS recusou a mudança de coleção (código %s)" % status.get("code")
        # O OBS pode fechar a conexão WebSocket ao mudar coleção
        try:
            self.ws.close()
        except OSError:
            pass
        self.ws = None
        self._last_scene = None
        return None

    def reconfigure(self, host, port, password, audio_inputs):
        """Atualiza os parâmetros de conexão e tenta reconectar ao OBS."""
        print("OBS reconfigurar: host=%s port=%s password_set=%s audio=%s"
              % (host, port, bool(password), audio_inputs))
        self.host = host
        self.port = port
        self.password = password
        self.fixed_audio = list(audio_inputs)
        self.audio_inputs = list(audio_inputs)
        self.audio_checked = 0.0
        self.last_attempt = 0.0
        self.error = "reconfigurando..."
        if self.ws is not None:
            try:
                self.ws.close()
            except OSError:
                pass
            self.ws = None
        return self.host, self.port, list(self.audio_inputs)

    def connection_status(self):
        """Retorna se está conectado ao OBS e o último erro, se houver."""
        return {
            "connected": self.ws is not None,
            "error": self.error,
            "host": self.host,
            "port": self.port,
        }


def get_visibility(obs, source_name):
    """Busca o estado de visibilidade (enabled) de source_name em todas as cenas do OBS.
    Retorna (visible_bool, error_string). visible_bool é None quando não encontrado."""
    if not isinstance(obs, OBS):
        return None, "objeto OBS inválido"
    scene_name = obs.state_cache_scene()
    print("get_visibility: cena_atual=%r sourceName=%r" % (scene_name, source_name))
    if not scene_name:
        return None, "nenhuma cena conhecida ainda; abra o deck para sincronizar com o OBS"

    # Tratamento especial para GC Geral: retorna se qualquer fonte da cena **GC GERAL está visível
    if source_name == "GC Geral":
        gc_scene = "**GC GERAL"
        print("get_visibility: gc_geral_alvo=%r" % gc_scene)
        try:
            scene_result = obs.batch([("GetSceneItemList", {"sceneName": gc_scene})])
        except Exception as e:
            print("get_visibility: gc_geral GetSceneItemList falhou=%s" % str(e))
            return None, "erro ao listar itens da cena %s: %s" % (gc_scene, str(e))

        scene_data = scene_result[0].get("responseData") or {}
        items = scene_data.get("sceneItems") or []
        any_enabled = any(bool(it.get("sceneItemEnabled")) for it in items if it.get("sourceName"))
        print("get_visibility: gc_geral itens=%d qualquer_visivel=%r" % (len(items), any_enabled))
        return any_enabled, None

    # Primeiro tenta na cena atual
    visible, err = obs._find_visibility_in_scene(scene_name, source_name)
    if visible is not None:
        return visible, None
    if err:
        return None, err

    # Se não encontrou, procura em todas as cenas listadas
    print("get_visibility: procurando em todas as cenas...")
    try:
        scenes_result = obs.batch([("GetSceneList", None)])
    except Exception as e:
        return None, "erro ao listar cenas: %s" % str(e)

    scenes_data = scenes_result[0].get("responseData") or {}
    all_scenes = scenes_data.get("scenes") or []
    print("get_visibility: total cenas=%d" % len(all_scenes))

    for s in all_scenes:
        s_name = s.get("sceneName")
        if not s_name or s_name == scene_name:
            continue
        print("get_visibility: testando cena=%r" % s_name)
        visible, err = obs._find_visibility_in_scene(s_name, source_name)
        if visible is not None:
            return visible, None
        if err:
            return None, err

    return None, "fonte '%s' não encontrada em nenhuma cena" % source_name


class Handler(BaseHTTPRequestHandler):
    obs = None  # definido em main()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html", "/configurar", "/configurar.html"):
            with open(os.path.join(HERE, "deck.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(self._state())
        elif path == "/api/button-images":
            collection = (parse_qs(parsed.query).get("collection") or [""])[0]
            try:
                if not collection.strip() or len(collection) > 200:
                    raise ValueError("nome da coleção de cenas inválido")
                with BUTTON_IMAGES_LOCK:
                    settings = load_button_image_settings()
                raw = settings["collections"].get(collection, {})
                images, icons = normalize_collection_value(raw)
                _, images, icons = validate_button_images(collection, images, icons)
                self._json({"collection": collection, "images": images, "icons": icons})
            except ValueError as e:
                self._json({"error": str(e)}, 400)
        elif path == "/api/config":
            try:
                with BUTTON_IMAGES_LOCK:
                    cfg = load_config()
                if Handler.obs is not None:
                    cfg["connection"] = Handler.obs.connection_status()
                self._json(cfg)
            except Exception as e:
                self._json({"error": str(e)}, 500)
        elif path == "/api/perfis":
            try:
                perfis = load_perfis()
                # Retorna apenas nomes e ativo, sem senhas por segurança
                perfis_publicos = {
                    "ativo": perfis.get("ativo"),
                    "perfis": {
                        nome: {k: v for k, v in p.items() if k != "senha"}
                        for nome, p in perfis.get("perfis", {}).items()
                    },
                }
                self._json(perfis_publicos)
            except Exception as e:
                self._json({"error": str(e)}, 500)
        elif path == "/api/visibility":
            try:
                name = (parse_qs(parsed.query).get("name") or [""])[0]
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("parâmetro 'name' é obrigatório")
                if Handler.obs is None:
                    return self._json({"error": "OBS não conectado"}, 400)
                visible, error = get_visibility(Handler.obs, name.strip())
                if error:
                    return self._json({"error": error}, 400)
                return self._json({"source": name.strip(), "visible": visible})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        elif path == "/api/visibility-sources":
            try:
                scene = (parse_qs(parsed.query).get("scene") or [""])[0]
                if not isinstance(scene, str) or not scene.strip():
                    raise ValueError("parâmetro 'scene' é obrigatório")
                if Handler.obs is None:
                    return self._json({"error": "OBS não conectado"}, 400)
                try:
                    result = Handler.obs.batch([("GetSceneItemList", {"sceneName": scene.strip()})])
                except Exception as e:
                    return self._json({"error": "erro ao listar itens da cena %s: %s" % (scene, str(e))}, 500)
                data = result[0].get("responseData") or {}
                items = data.get("sceneItems") or []
                sources = []
                for it in items:
                    sname = it.get("sourceName")
                    if not sname:
                        continue
                    sources.append({
                        "sourceName": sname,
                        "sceneItemId": it.get("sceneItemId"),
                        "visible": bool(it.get("sceneItemEnabled")),
                        "isGroup": (it.get("itemKind") or "").lower() in ("group", "group_scene_item", "source_group"),
                    })
                return self._json({"scene": scene.strip(), "sources": sources})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        else:
            self._send(404, b"Not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/button-images":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                if length > MAX_IMAGE_REQUEST_BYTES:
                    return self._json({"error": "requisição de imagens excede 12 MiB"}, 413)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                collection = body.get("collection")
                if not isinstance(collection, str):
                    raise ValueError("nome da coleção de cenas inválido")
                images = body.get("images")
                if not isinstance(images, dict):
                    images = {}
                icons = body.get("icons")
                if not isinstance(icons, dict):
                    icons = {}
                images, icons = save_button_images(collection, images, icons)
            except (ValueError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi possível salvar imagens: %s" % e}, 500)
            return self._json({"collection": collection, "images": images, "icons": icons})
        if path == "/api/config":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                senha = body.get("senha", "")
                obs_host = body.get("obs_host", "localhost")
                obs_porta = int(body.get("obs_porta", 4455))
                porta = int(body.get("porta", 8000))
                audio = body.get("audio", [])
                if not isinstance(audio, list):
                    raise ValueError("áudio deve ser uma lista")
                print("POST /api/config: salvando senha=%s obs_host=%s obs_porta=%s porta=%s audio=%s"
                      % (senha, obs_host, obs_porta, porta, audio))
                with BUTTON_IMAGES_LOCK:
                    save_config({
                        "senha": senha,
                        "obs_host": obs_host,
                        "obs_porta": obs_porta,
                        "porta": porta,
                        "audio": audio,
                    })
                    if Handler.obs is not None:
                        Handler.obs.reconfigure(obs_host, obs_porta, senha, audio)
                print("POST /api/config: salvo com sucesso")
                return self._json({"ok": True, "senha": senha, "obs_host": obs_host,
                                   "obs_porta": obs_porta, "porta": porta, "audio": audio})
            except (ValueError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi possível salvar config: %s" % e}, 500)
        if path == "/api/visibility":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                raw_body = self.rfile.read(length) or b"{}"
                print("POST /api/visibility: corpo bruto=%s" % raw_body[:200])
                body = json.loads(raw_body)
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                source = body.get("name")
                print("POST /api/visibility: name=%r, Handler.obs=%s" % (source, Handler.obs is not None))
                if not isinstance(source, str) or not source.strip():
                    raise ValueError("fonte inválida")
                print("POST /api/visibility: fonte=%s" % source)
                if Handler.obs is not None:
                    msg = Handler.obs.toggleVisibility(source.strip())
                else:
                    msg = "OBS não conectado (Handler.obs é None)"
                print("POST /api/visibility: resultado=%r" % msg)
                if msg:
                    return self._json({"error": msg}, 400)
                return self._json({"ok": True, "source": source})
            except (ValueError, TypeError) as e:
                print("POST /api/visibility: erro=%s" % str(e))
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi possível alternar visibilidade: %s" % e}, 500)
        if path == "/api/perfis":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                action = body.get("action", "salvar")
                nome = body.get("nome", "").strip()
                if not nome:
                    raise ValueError("nome do perfil é obrigatório")
                if action == "salvar":
                    perfil = {
                        "senha": body.get("senha", ""),
                        "obs_host": body.get("obs_host", "localhost"),
                        "obs_porta": int(body.get("obs_porta", 4455)),
                        "porta": int(body.get("porta", 8000)),
                        "audio": body.get("audio", []),
                    }
                    perfis = load_perfis()
                    perfis.setdefault("perfis", {})[nome] = perfil
                    save_perfis(perfis)
                    return self._json({"ok": True, "nome": nome, "acao": "salvo"})
                elif action == "carregar":
                    ok, msg = aplicar_perfil_ao_config(nome)
                    if ok:
                        return self._json({"ok": True, "nome": nome, "acao": "carregado", "mensagem": msg})
                    else:
                        return self._json({"error": msg}, 400)
                elif action == "excluir":
                    perfis = load_perfis()
                    if nome not in perfis.get("perfis", {}):
                        return self._json({"error": "perfil '%s' não encontrado" % nome}, 404)
                    del perfis["perfis"][nome]
                    if perfis.get("ativo") == nome:
                        perfis["ativo"] = None
                    save_perfis(perfis)
                    return self._json({"ok": True, "nome": nome, "acao": "excluído"})
                else:
                    raise ValueError("ação desconhecida: %s" % action)
            except (ValueError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi operações com perfis: %s" % e}, 500)
        if path == "/api/refresh-audio":
            try:
                if Handler.obs is not None:
                    Handler.obs.audio_checked = 0  # Forçar atualização na próxima chamada
                    Handler.obs._refresh_audio_inputs()
                    self._json({"ok": True, "audio_inputs": Handler.obs.audio_inputs})
                else:
                    self._json({"error": "OBS não conectado"}, 400)
            except Exception as e:
                self._json({"error": str(e)}, 500)
        if path == "/api/neo-cameras":
            try:
                with BUTTON_IMAGES_LOCK:
                    cfg = load_config()
                cameras = cfg.get("neo_cameras", [])
                if not isinstance(cameras, list):
                    cameras = []
                self._json({"ok": True, "cameras": cameras})
            except Exception as e:
                self._json({"error": str(e)}, 500)
        if path == "/api/set-scene-collection":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                collection_name = body.get("collectionName", "").strip()
                if not collection_name:
                    raise ValueError("nome da coleção é obrigatório")
                print("POST /api/set-scene-collection: coleção=%r" % collection_name)
                if Handler.obs is not None:
                    msg = Handler.obs.set_scene_collection(collection_name)
                else:
                    msg = "OBS não conectado (Handler.obs é None)"
                print("POST /api/set-scene-collection: resultado=%r" % msg)
                if msg:
                    return self._json({"error": msg}, 400)
                return self._json({"ok": True, "collectionName": collection_name})
            except (ValueError, TypeError) as e:
                print("POST /api/set-scene-collection: erro=%s" % str(e))
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi possível mudar coleção: %s" % e}, 500)
        if path == "/api/debug":
            try:
                handler_obs = Handler.obs
                if handler_obs is None:
                    self._json({"connected": False, "error": "Handler.obs é None"})
                    return
                debug = {
                    "connected": handler_obs.ws is not None,
                    "host": handler_obs.host,
                    "port": handler_obs.port,
                    "audio_inputs": handler_obs.audio_inputs,
                    "audio_checked": handler_obs.audio_checked,
                    "last_scene": handler_obs._last_scene,
                    "error": handler_obs.error,
                }
                try:
                    state = handler_obs.state()
                    debug["state_audio"] = state.get("audio", [])
                    debug["state_connected"] = state.get("connected", False)
                except Exception as e:
                    debug["state_error"] = str(e)
                self._json(debug)
            except Exception as e:
                self._json({"error": str(e)}, 500)
        if path == "/api/neo-cameras":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("tamanho da requisição inválido")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("corpo JSON inválido")
                action = body.get("action", "salvar")
                if action == "salvar":
                    cameras = body.get("cameras", [])
                    if not isinstance(cameras, list):
                        raise ValueError("cameras deve ser uma lista")
                    for c in cameras:
                        if not isinstance(c, dict):
                            raise ValueError("cada câmera deve ser um objeto")
                        if not c.get("nome") or not c.get("host"):
                            raise ValueError("nome e host são obrigatórios")
                        c.setdefault("porta", 80)
                        c.setdefault("neo_id", "")
                    with BUTTON_IMAGES_LOCK:
                        cfg = load_config()
                        cfg["neo_cameras"] = cameras
                        save_config(cfg)
                    self._json({"ok": True, "cameras": cameras})
                elif action == "comando":
                    nome = body.get("nome", "").strip()
                    comando = body.get("comando", "").strip()
                    valor = body.get("valor", "")
                    if not nome or not comando:
                        raise ValueError("nome e comando são obrigatórios")
                    with BUTTON_IMAGES_LOCK:
                        cfg = load_config()
                    cameras = cfg.get("neo_cameras", [])
                    cam = None
                    for c in cameras:
                        if c.get("nome") == nome:
                            cam = c
                            break
                    if not cam:
                        return self._json({"error": "câmera '%s' não encontrada" % nome}, 404)
                    host = cam.get("host", "localhost")
                    porta = int(cam.get("porta", 80))
                    neo_id = cam.get("neo_id", "")
                    payload = json.dumps({
                        "neo_id": neo_id,
                        "comando": comando,
                        "valor": valor,
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        "http://%s:%d/neo" % (host, porta),
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            resp.read()
                    except Exception as e:
                        return self._json({"error": "não foi possível enviar comando para %s: %s" % (nome, str(e))}, 502)
                    self._json({"ok": True, "nome": nome, "comando": comando})
                else:
                    raise ValueError("ação desconhecida: %s" % action)
            except (ValueError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "não foi possível processar câmeras neo: %s" % e}, 500)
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


def save_config(config):
    """Salva a configuração no config.json."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", delete=False,
                dir=os.path.dirname(CONFIG_FILE), prefix=".config-") as f:
            temp_path = f.name
            json.dump(config, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(temp_path, CONFIG_FILE)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
    return config


def load_perfis():
    """Carrega perfis de dispositivo salvos."""
    try:
        with open(PERFIS_FILE, encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"perfis": {}, "ativo": None}
        return data
    except FileNotFoundError:
        return {"perfis": {}, "ativo": None}
    except ValueError:
        return {"perfis": {}, "ativo": None}


def save_perfis(data):
    """Salva perfis de dispositivo no perfis.json."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", delete=False,
                dir=os.path.dirname(PERFIS_FILE), prefix=".perfis-") as f:
            temp_path = f.name
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(temp_path, PERFIS_FILE)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
    return data


def get_perfil_ativo():
    """Retorna o nome do perfil atualmente ativo."""
    perfis = load_perfis()
    return perfis.get("ativo")


def set_perfil_ativo(nome):
    """Define qual perfil está ativo."""
    perfis = load_perfis()
    perfis["ativo"] = nome
    save_perfis(perfis)


def aplicar_perfil_ao_config(nome):
    """Aplica um perfil salvo como configuração atual e tenta reconectar ao OBS."""
    perfis = load_perfis()
    perfis_dict = perfis.get("perfis", {})
    if nome not in perfis_dict:
        return False, "perfil '%s' não encontrado" % nome
    perfil = perfis_dict[nome]
    novo_config = {
        "senha": perfil.get("senha", ""),
        "obs_host": perfil.get("obs_host", "localhost"),
        "obs_porta": int(perfil.get("obs_porta", 4455)),
        "porta": int(perfil.get("porta", 8000)),
        "audio": perfil.get("audio", []),
    }
    save_config(novo_config)
    set_perfil_ativo(nome)
    if Handler.obs is not None:
        Handler.obs.reconfigure(
            novo_config["obs_host"],
            novo_config["obs_porta"],
            novo_config["senha"],
            novo_config["audio"],
        )
    return True, "perfil '%s' aplicado" % nome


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
    state = Handler.obs.state()
    if state.get("connected"):
        print("Conectado ao OBS: %d cenas, %d fontes de áudio." % (len(state["scenes"]), len(state["audio"])))
    else:
        print("Aviso: %s. Vou continuar tentando sozinho." % state.get("error"))
    print("Ctrl+C para sair.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
