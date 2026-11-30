"""Offline checks for the custom image provider CLI."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "imagegen-tardis" / "scripts" / "image_gen.py"
spec = importlib.util.spec_from_file_location("imagegen_tardis", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
PNG = b"\x89PNG\r\n\x1a\n" + b"offline-test"


class FakeImages:
    def __init__(self):
        self.method = None
        self.options = None

    def generate(self, **options):
        self.method, self.options = "generate", options
        return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(PNG).decode())])

    def edit(self, **options):
        self.method, self.options = "edit", options
        return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(PNG).decode())])


class FakeOpenAI:
    last_client = None

    def __init__(self, **options):
        self.options = options
        self.images = FakeImages()
        FakeOpenAI.last_client = self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeConnectionError(Exception):
    pass


class FailingImages:
    def generate(self, **_options):
        raise FakeConnectionError("network unavailable")

    def edit(self, **_options):
        raise FakeConnectionError("network unavailable")


class FailingOpenAI:
    def __init__(self, **_options):
        self.images = FailingImages()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeHTTPError(Exception):
    status_code = 429


class HTTPErrorImages:
    def generate(self, **_options):
        raise FakeHTTPError("rate limited")

    def edit(self, **_options):
        raise FakeHTTPError("rate limited")


class HTTPErrorOpenAI:
    def __init__(self, **_options):
        self.images = HTTPErrorImages()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ImageGenTests(unittest.TestCase):
    def test_default_and_draft_models_are_sent_for_generate_and_edit(self):
        for command in ("generate", "edit"):
            for flags, expected_model in (
                ([], "gpt-image-2.6-sunburst"),
                (["--draft"], "gpt-image-2.6-flare"),
            ):
                with self.subTest(command=command, model=expected_model):
                    with TemporaryDirectory() as temp_dir:
                        root = Path(temp_dir)
                        credentials = root / "credentials.json"
                        credentials.write_text(json.dumps({"api_key": "test-key"}), encoding="utf-8")
                        source = root / "source.png"
                        source.write_bytes(PNG)
                        out = root / "image.png"
                        args = module._parser().parse_args([
                            command, "--prompt", "preserve layout and text", *flags,
                            "--credential-file", str(credentials), "--out", str(out),
                            "--size", "1536x1024", "--quality", "high",
                            *( ["--image", str(source)] if command == "edit" else []),
                        ])
                        with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FakeOpenAI)}):
                            module.run(args)
                        self.assertEqual(out.read_bytes(), PNG)
                        self.assertEqual(FakeOpenAI.last_client.images.method, command)
                        options = FakeOpenAI.last_client.images.options
                        self.assertEqual(options["model"], expected_model)
                        self.assertEqual(options["prompt"], "preserve layout and text")
                        self.assertEqual(options["size"], "1536x1024")
                        self.assertEqual(options["quality"], "high")
                        self.assertEqual(options["n"], 1)
                        self.assertEqual(FakeOpenAI.last_client.options["max_retries"], 0)

    def test_draft_and_explicit_model_are_mutually_exclusive(self):
        for flags in (
            ["--draft", "--model", "custom-model"],
            ["--model", "custom-model", "--draft"],
        ):
            with self.subTest(flags=flags):
                with patch("sys.stderr", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as context:
                        module._parser().parse_args(["generate", *flags])
                self.assertEqual(context.exception.code, 2)

    def test_draft_dry_run_needs_no_credentials_or_provider(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            out = root / "draft.png"
            args = module._parser().parse_args([
                "generate", "--draft", "--prompt", "test", "--dry-run",
                "--credential-file", str(root / "missing.json"), "--out", str(out),
            ])
            with patch.object(module, "_api_key", side_effect=AssertionError("must not read credentials")):
                with patch.dict(sys.modules, {"openai": None}):
                    self.assertEqual(module.run(args), [out])
            self.assertFalse(out.exists())

    def test_generate_uses_auth_model_and_writes_image(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            auth = root / "auth.json"
            auth.write_text(json.dumps({"OPENAI_API_KEY": "test-key"}), encoding="utf-8")
            out = root / "image.png"
            args = module._parser().parse_args([
                "generate", "--prompt", "test", "--model", "custom-model",
                "--credential-file", str(root / "missing-credentials.json"),
                "--auth-file", str(auth), "--out", str(out),
            ])
            with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FakeOpenAI)}):
                module.run(args)
            self.assertEqual(out.read_bytes(), PNG)
            self.assertEqual(FakeOpenAI.last_client.options, {
                "api_key": "test-key", "base_url": module.DEFAULT_BASE_URL, "max_retries": 0,
            })
            self.assertEqual(FakeOpenAI.last_client.images.options["model"], "custom-model")
            self.assertEqual(FakeOpenAI.last_client.images.method, "generate")
            with self.assertRaisesRegex(ValueError, "already exists"):
                module.run(args)

    def test_preflight_checks_credentials_without_provider_request(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"api_key": "secret-key"}), encoding="utf-8")
            out = root / "image.png"
            args = module._parser().parse_args([
                "generate", "--prompt", "test", "--preflight", "--dry-run",
                "--credential-file", str(credentials), "--out", str(out),
            ])
            with patch.dict(sys.modules, {"openai": None}):
                with patch("builtins.print") as output:
                    self.assertEqual(module.run(args), [out])
            self.assertTrue(any("Credentials configured" in str(call) for call in output.call_args_list))
            self.assertFalse(out.exists())

    def test_preflight_missing_key_requests_user_configuration(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            out = root / "image.png"
            args = module._parser().parse_args([
                "generate", "--prompt", "test", "--preflight", "--dry-run",
                "--credential-file", str(root / "missing.json"), "--out", str(out),
            ])
            with patch.dict(sys.modules, {"openai": None}):
                with self.assertRaises(module.CredentialRequiredError) as context:
                    module.run(args)
            self.assertIn("CREDENTIAL_REQUIRED", str(context.exception))
            self.assertIn("hidden configure prompt", str(context.exception))
            self.assertFalse(out.exists())

    def test_connection_failure_reports_safe_diagnostics_and_unknown_status(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"api_key": "secret-key"}), encoding="utf-8")
            out = root / "image.png"
            status = root / "status.json"
            args = module._parser().parse_args([
                "generate", "--prompt", "private prompt", "--credential-file", str(credentials),
                "--out", str(out), "--status-file", str(status), "--request-id", "item-1",
            ])
            with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FailingOpenAI)}):
                with self.assertRaises(module.ProviderRequestError) as context:
                    module.run(args)
            self.assertTrue(context.exception.uncertain)
            self.assertIn("phase=provider_request", str(context.exception))
            self.assertIn("http_status=none", str(context.exception))
            self.assertNotIn("private prompt", str(context.exception))
            self.assertNotIn("secret-key", status.read_text(encoding="utf-8"))
            record = json.loads(status.read_text(encoding="utf-8"))["requests"]["item-1"]
            self.assertEqual(record["status"], "unknown")

    def test_http_failure_is_failed_and_keeps_status_code(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"api_key": "test-key"}), encoding="utf-8")
            out = root / "image.png"
            status = root / "status.json"
            args = module._parser().parse_args([
                "generate", "--prompt", "test", "--credential-file", str(credentials),
                "--out", str(out), "--status-file", str(status), "--request-id", "item-429",
            ])
            with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=HTTPErrorOpenAI)}):
                with self.assertRaises(module.ProviderRequestError) as context:
                    module.run(args)
            self.assertFalse(context.exception.uncertain)
            self.assertIn("http_status=429", str(context.exception))
            record = json.loads(status.read_text(encoding="utf-8"))["requests"]["item-429"]
            self.assertEqual(record["status"], "failed")

    def test_resume_reuses_valid_existing_output_without_provider_request(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            out = root / "image.png"
            out.write_bytes(PNG)
            status = root / "status.json"
            args = module._parser().parse_args([
                "generate", "--prompt", "test", "--resume", "--out", str(out),
                "--status-file", str(status), "--request-id", "item-1",
                "--credential-file", str(root / "missing.json"),
            ])
            with patch.object(module, "_request_images", side_effect=AssertionError("must not request")):
                self.assertEqual(module.run(args), [out])
            record = json.loads(status.read_text(encoding="utf-8"))["requests"]["item-1"]
            self.assertEqual(record["status"], "succeeded")
            self.assertEqual(record["detail"], "all_outputs_already_present")

    def test_status_manifest_records_success_without_prompt_or_key(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"api_key": "secret-key"}), encoding="utf-8")
            out = root / "image.png"
            status = root / "status.json"
            args = module._parser().parse_args([
                "generate", "--prompt", "private prompt", "--credential-file", str(credentials),
                "--out", str(out), "--status-file", str(status), "--request-id", "item-1",
            ])
            with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FakeOpenAI)}):
                module.run(args)
            record = json.loads(status.read_text(encoding="utf-8"))["requests"]["item-1"]
            self.assertEqual(record["status"], "succeeded")
            self.assertNotIn("private prompt", status.read_text(encoding="utf-8"))
            self.assertNotIn("secret-key", status.read_text(encoding="utf-8"))

    def test_saved_credential_file_is_used(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"api_key": "saved-key"}), encoding="utf-8")
            self.assertEqual(module._api_key(credentials), "saved-key")

    def test_legacy_auth_file_requires_explicit_path(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            auth = root / "auth.json"
            auth.write_text(json.dumps({"OPENAI_API_KEY": "legacy-key"}), encoding="utf-8")
            self.assertEqual(module._api_key(root / "missing.json", auth_path=auth), "legacy-key")

    def test_explicit_legacy_file_overrides_saved_credential(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            credentials = root / "credentials.json"
            auth = root / "auth.json"
            credentials.write_text(json.dumps({"api_key": "saved-key"}), encoding="utf-8")
            auth.write_text(json.dumps({"OPENAI_API_KEY": "legacy-key"}), encoding="utf-8")
            self.assertEqual(module._api_key(credentials, auth_path=auth), "legacy-key")

    def test_missing_key_requires_user_configuration(self):
        with TemporaryDirectory() as temp_dir:
            credential_path = Path(temp_dir) / "missing.json"
            with self.assertRaisesRegex(ValueError, "Ask the user") as context:
                module._api_key(credential_path)
            self.assertNotIn("test-key", str(context.exception))

    def test_configure_saves_key_without_printing_it(self):
        with TemporaryDirectory() as temp_dir:
            credential_path = Path(temp_dir) / "nested" / "credentials.json"
            args = module._parser().parse_args([
                "configure", "--credential-file", str(credential_path),
            ])
            with patch.object(module.getpass, "getpass", return_value="  saved-key  "):
                with patch("builtins.print") as output:
                    module.run(args)
            self.assertEqual(json.loads(credential_path.read_text(encoding="utf-8")), {
                "api_key": "saved-key",
            })
            self.assertNotIn("saved-key", " ".join(str(call) for call in output.call_args_list))

    def test_configure_rejects_empty_key(self):
        with TemporaryDirectory() as temp_dir:
            args = module._parser().parse_args([
                "configure", "--credential-file", str(Path(temp_dir) / "credentials.json"),
            ])
            with patch.object(module.getpass, "getpass", return_value="  "):
                with self.assertRaisesRegex(ValueError, "cannot be empty"):
                    module.run(args)

    def test_edit_passes_image_file(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            auth = root / "auth.json"
            auth.write_text(json.dumps({"OPENAI_API_KEY": "test-key"}), encoding="utf-8")
            source = root / "source.png"
            source.write_bytes(PNG)
            args = module._parser().parse_args([
                "edit", "--prompt", "change background", "--image", str(source),
                "--credential-file", str(root / "missing-credentials.json"),
                "--auth-file", str(auth), "--out", str(root / "edited.png"),
            ])
            with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FakeOpenAI)}):
                module.run(args)
            self.assertEqual(FakeOpenAI.last_client.images.method, "edit")
            self.assertEqual(FakeOpenAI.last_client.images.options["image"].name, str(source))


if __name__ == "__main__":
    unittest.main()
