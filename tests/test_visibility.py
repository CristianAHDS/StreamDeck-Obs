import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.parse import quote

import obs_deck


class VisibilityTests(unittest.TestCase):
    def test_reads_current_visibility_from_obs_not_a_ui_default(self):
        obs = obs_deck.OBS.__new__(obs_deck.OBS)
        obs._last_scene = "Cam 3"

        def fake_batch(requests):
            request_type, data = requests[0]
            if request_type == "GetSceneItemList":
                if data["sceneName"] == "Cam 3":
                    return [{"responseData": {"sceneItems": []}}]
                if data["sceneName"] == "**GC LOWER":
                    return [{"responseData": {"sceneItems": [{
                        "sourceName": "LT | EDITÁVEL",
                        "sceneItemId": 102,
                        "sceneItemEnabled": False,
                    }]}}]
            elif request_type == "GetSceneList":
                return [{"responseData": {"scenes": [
                    {"sceneName": "Cam 3"},
                    {"sceneName": "**GC LOWER"},
                ]}}]
            self.fail("request inesperado: %r %r" % (request_type, data))

        obs.batch = fake_batch

        visible, error = obs_deck.get_visibility(obs, "LT | EDITÁVEL")

        self.assertIsNone(error)
        self.assertIs(visible, False)

    def test_toggles_matching_item_in_another_scene_with_obs_v5_request(self):
        obs = obs_deck.OBS.__new__(obs_deck.OBS)
        obs._last_scene = "Cam 3"
        calls = []

        def fake_batch(requests):
            calls.extend(requests)
            results = []
            for request_type, data in requests:
                if request_type == "GetSceneItemList":
                    if data["sceneName"] == "**GC LOWER":
                        results.append({"responseData": {"sceneItems": [{
                            "sourceName": "LT | EDITÁVEL",
                            "sceneItemId": 102,
                            "sceneItemEnabled": True,
                        }]}})
                    else:
                        results.append({"responseData": {"sceneItems": []}})
                elif request_type == "GetSceneList":
                    results.append({"responseData": {"scenes": [
                        {"sceneName": "Cam 3"},
                        {"sceneName": "**GC LOWER"},
                    ]}})
                elif request_type == "SetSceneItemEnabled":
                    results.append({"requestStatus": {"result": True, "code": 100}})
                else:
                    results.append({"requestStatus": {
                        "result": False,
                        "code": 204,
                        "comment": "Your request type is not valid.",
                    }})
            return results

        obs.batch = fake_batch

        error = obs.toggleVisibility("LT | EDITÁVEL")

        self.assertIsNone(error)
        self.assertIn(("SetSceneItemEnabled", {
            "sceneName": "**GC LOWER",
            "sceneItemId": 102,
            "sceneItemEnabled": False,
        }), calls)

    def test_toggles_item_nested_in_group_using_group_scene_name(self):
        obs = obs_deck.OBS.__new__(obs_deck.OBS)
        obs._last_scene = "Cena"
        calls = []

        def fake_batch(requests):
            calls.extend(requests)
            results = []
            for request_type, data in requests:
                if request_type == "GetSceneItemList":
                    results.append({"responseData": {"sceneItems": [{
                        "sourceName": "GC LOWER",
                        "sceneItemId": 7,
                        "sceneItemEnabled": True,
                        "isGroup": True,
                    }]}})
                elif request_type == "GetGroupSceneItemList":
                    if data == {"sceneName": "Cena", "groupSceneItemId": 7}:
                        results.append({"responseData": {"sceneItems": [{
                            "sourceName": "LT | EDITÁVEL",
                            "sceneItemId": 12,
                            "sceneItemEnabled": True,
                        }]}})
                    else:
                        results.append({"responseData": {"sceneItems": []}})
                elif request_type == "SetSceneItemEnabled":
                    results.append({"requestStatus": {"result": True, "code": 100}})
                else:
                    results.append({"requestStatus": {
                        "result": False,
                        "code": 204,
                        "comment": "Your request type is not valid.",
                    }})
            return results

        obs.batch = fake_batch

        error = obs.toggleVisibility("LT | EDITÁVEL")

        self.assertIsNone(error)
        self.assertIn(("GetGroupSceneItemList", {"sceneName": "Cena", "groupSceneItemId": 7}), calls)
        self.assertIn(("SetSceneItemEnabled", {
            "sceneName": "Cena",
            "groupSceneItemId": 7,
            "sceneItemId": 12,
            "sceneItemEnabled": False,
        }), calls)


class VisibilityApiTests(unittest.TestCase):
    def setUp(self):
        self.previous_obs = obs_deck.Handler.obs
        self.obs = obs_deck.OBS.__new__(obs_deck.OBS)
        self.obs._last_scene = "Cam 3"

        def fake_batch(requests):
            request_type, data = requests[0]
            if request_type == "GetSceneItemList":
                if data["sceneName"] == "Cam 3":
                    return [{"responseData": {"sceneItems": []}}]
                if data["sceneName"] == "**GC LOWER":
                    return [{"responseData": {"sceneItems": [{
                        "sourceName": "LT | EDITÁVEL",
                        "sceneItemId": 102,
                        "sceneItemEnabled": False,
                    }]}}]
            if request_type == "GetSceneList":
                return [{"responseData": {"scenes": [
                    {"sceneName": "Cam 3"}, {"sceneName": "**GC LOWER"},
                ]}}]
            raise AssertionError("request inesperado: %r %r" % (request_type, data))

        self.obs.batch = fake_batch
        obs_deck.Handler.obs = self.obs
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), obs_deck.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        obs_deck.Handler.obs = self.previous_obs

    def test_get_visibility_api_returns_actual_obs_state(self):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=3
        )
        connection.request("GET", "/api/visibility?name=" + quote("LT | EDITÁVEL"))
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()

        self.assertEqual(response.status, 200)
        self.assertEqual(data, {"source": "LT | EDITÁVEL", "visible": False})


if __name__ == "__main__":
    unittest.main()
