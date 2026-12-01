import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import obs_deck


class ButtonImageApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.image_file = self.temp_dir.name + "/button-images.json"
        self.image_file_patch = patch.object(
            obs_deck, "BUTTON_IMAGES_FILE", self.image_file, create=True
        )
        self.image_file_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), obs_deck.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.image_file_patch.stop()
        self.temp_dir.cleanup()

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        data = response.read()
        status = response.status
        connection.close()
        return status, data

    def test_missing_collection_has_empty_image_map(self):
        status, data = self.request("GET", "/api/button-images?collection=Podcast")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"collection": "Podcast", "images": {}})

    def test_image_links_are_saved_separately_for_each_scene_collection(self):
        intro_url = "https://cdn.example.net/podcast/intro.png"
        game_url = "https://cdn.example.net/games/title.webp"
        status, _ = self.request("POST", "/api/button-images", {
            "collection": "Podcast",
            "images": {"scene:Introdução": intro_url},
        })
        self.assertEqual(status, 200)

        status, _ = self.request("POST", "/api/button-images", {
            "collection": "Games",
            "images": {"scene:Início": game_url},
        })
        self.assertEqual(status, 200)

        status, data = self.request("GET", "/api/button-images?collection=Podcast")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["images"], {"scene:Introdução": intro_url})

        status, data = self.request("GET", "/api/button-images?collection=Games")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["images"], {"scene:Início": game_url})

    def test_existing_image_link_can_be_edited_and_removed(self):
        first_url = "https://cdn.example.net/images/first.png"
        edited_url = "https://cdn.example.net/images/edited.png"
        self.request("POST", "/api/button-images", {
            "collection": "Podcast", "images": {"scene:Intro": first_url},
        })
        status, _ = self.request("POST", "/api/button-images", {
            "collection": "Podcast", "images": {"scene:Intro": edited_url},
        })
        self.assertEqual(status, 200)
        status, data = self.request("GET", "/api/button-images?collection=Podcast")
        self.assertEqual(json.loads(data)["images"], {"scene:Intro": edited_url})

        status, _ = self.request("POST", "/api/button-images", {
            "collection": "Podcast", "images": {},
        })
        self.assertEqual(status, 200)
        status, data = self.request("GET", "/api/button-images?collection=Podcast")
        self.assertEqual(json.loads(data)["images"], {})

    def test_unsafe_image_urls_are_rejected(self):
        for image_url in (
                "javascript:alert(1)", "https://", 'https://images.example.net/a\");color:red'):
            status, _ = self.request("POST", "/api/button-images", {
                "collection": "Podcast",
                "images": {"scene:Introdução": image_url},
            })
            self.assertEqual(status, 400)

    def test_existing_data_url_settings_remain_compatible(self):
        image = "data:image/jpeg;base64,aGVsbG8="
        status, _ = self.request("POST", "/api/button-images", {
            "collection": "Podcast", "images": {"control:stream": image},
        })
        self.assertEqual(status, 200)
        status, data = self.request("GET", "/api/button-images?collection=Podcast")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["images"], {"control:stream": image})

    def test_obs_state_includes_scene_collection_names(self):
        obs = obs_deck.OBS("localhost", 4455, "", ["Mic/Aux"])

        def fake_batch(requests):
            if any(request[0] == "GetSceneCollectionList" for request in requests):
                results = [
                    {"responseData": {"scenes": [], "currentProgramSceneName": ""}},
                    {"responseData": {"outputActive": False}},
                    {"responseData": {"outputActive": False, "outputPaused": False}},
                    {"responseData": {
                        "currentSceneCollectionName": "Podcast",
                        "sceneCollections": ["Podcast", "Games"],
                    }},
                    {"requestStatus": {"result": True},
                     "responseData": {"inputMuted": False}},
                ]
                self.assertEqual(len(requests), 5)
                return results
            return [
                {"responseData": {"scenes": [], "currentProgramSceneName": ""}},
                {"responseData": {"outputActive": False}},
                {"responseData": {"outputActive": False, "outputPaused": False}},
                {"requestStatus": {"result": True},
                 "responseData": {"inputMuted": False}},
            ]

        obs.batch = fake_batch
        state = obs.state()

        self.assertEqual(state.get("sceneCollection"), "Podcast")
        self.assertEqual(state.get("sceneCollections"), ["Podcast", "Games"])

    def test_configuration_url_serves_deck_with_modal(self):
        status, data = self.request("GET", "/configurar")

        self.assertEqual(status, 200)
        self.assertIn(b'id="imageModal"', data)
        self.assertIn(b'id="collectionSelect"', data)
        self.assertIn(b'id="openSettings"', data)
        self.assertIn(b"Cole o link direto da imagem", data)


if __name__ == "__main__":
    unittest.main()
