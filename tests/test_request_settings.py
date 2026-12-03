"""Verify provider inheritance and exact Responses parameters without network traffic."""

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from capture_response import capture_response
from provider_inventory import parse_provider


class RequestSettingsChecks(unittest.TestCase):
    """Check the actual HTTP payload and saved evidence using an offline transport."""

    def test_configured_and_overridden_model_effort_reach_the_request_and_record(self):
        key = "offline-secret-never-export-this"
        settings = {"auth": {"OPENAI_API_KEY": key}, "config":
                    'model = "configured-model"\nmodel_reasoning_effort = "high"\nmodel_provider = "test"\n'
                    '[model_providers.test]\nbase_url = "https://offline.invalid/v1"\nwire_api = "responses"\n'}
        configured = parse_provider("p1", "Test", True, json.dumps(settings))
        self.assertEqual(configured.reasoning_effort, "high")
        self.assertNotIn(key, repr(configured))
        seen = []

        def handle(request):
            payload = json.loads(request.content)
            seen.append(payload)
            self.assertEqual(str(request.url), "https://offline.invalid/v1/responses")
            return httpx.Response(200, json={"status": "completed", "model": payload["model"],
                                           "output": [{"type": "message", "content": [{"type": "output_text", "text": "3, 4, 5"}]}]})

        with tempfile.TemporaryDirectory() as temporary, httpx.Client(transport=httpx.MockTransport(handle)) as client:
            for index, effort in enumerate(("high", "low", "medium", "xhigh", None)):
                provider = replace(configured, model="requested-model", reasoning_effort=effort)
                result = capture_response(provider, provider.base_url, "original prompt", Path(temporary) / str(index), client=client, supervised=True)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(seen[-1]["model"], "requested-model")
                self.assertEqual(seen[-1]["input"], "original prompt")
                self.assertNotIn(key, json.dumps(result))
                for parameters in (seen[-1], result["parameters"]):
                    if effort is None:
                        self.assertNotIn("reasoning", parameters)
                    else:
                        self.assertEqual(parameters["reasoning"], {"effort": effort})
        settings["config"] = settings["config"].replace('model_reasoning_effort = "high"\n', '')
        self.assertIsNone(parse_provider("p1", "Test", True, json.dumps(settings)).reasoning_effort)


if __name__ == "__main__":
    unittest.main()
