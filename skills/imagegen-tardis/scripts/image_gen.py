#!/usr/bin/env python3
"""Generate or edit images through the configured OpenAI-compatible provider."""

from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from urllib.parse import urlparse
from urllib.request import urlopen


DEFAULT_BASE_URL = "https://sub-tardis.ai-you.top/v1"
DEFAULT_MODEL = "gpt-image-2.6-sunburst"
DRAFT_MODEL = "gpt-image-2.6-flare"
DEFAULT_CREDENTIAL_FILE = Path.home() / ".tardis-skill" / "imagegen-tardis" / "credentials.json"
IMAGE_SUFFIXES = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}


class ProviderRequestError(RuntimeError):
    """A provider or image download failure with safe diagnostic details."""

    def __init__(self, phase: str, base_url: str, cause: Exception, elapsed: float):
        self.phase = phase
        self.host = urlparse(base_url).hostname or "unknown"
        self.cause_type = type(cause).__name__
        self.status_code = getattr(cause, "status_code", None)
        self.elapsed = elapsed
        self.uncertain = phase == "provider_request" and self.status_code is None
        super().__init__(self._message())

    def _message(self) -> str:
        status = self.status_code if self.status_code is not None else "none"
        state = "unknown" if self.uncertain else "failed"
        return (
            f"phase={self.phase}; host={self.host}; error={self.cause_type}; "
            f"http_status={status}; state={state}; elapsed={self.elapsed:.1f}s"
        )


class CredentialRequiredError(ValueError):
    """The local credential file is missing or needs user configuration."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(
            "CREDENTIAL_REQUIRED: Tardis API key is not configured. "
            f"Ask the user to enter it through the hidden configure prompt, then save it to {path}"
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("generate", "edit", "configure"))
    prompt = parser.add_mutually_exclusive_group()
    prompt.add_argument("--prompt")
    prompt.add_argument("--prompt-file", type=Path)
    parser.add_argument("--image", type=Path, action="append", default=[])
    parser.add_argument("--mask", type=Path)
    parser.add_argument("--out", type=Path)
    model = parser.add_mutually_exclusive_group()
    model.add_argument("--model", default=DEFAULT_MODEL,
                       help="Image model (default: %(default)s)")
    model.add_argument("--draft", dest="model", action="store_const", const=DRAFT_MODEL,
                       help=f"Use {DRAFT_MODEL} for a quick draft")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--credential-file", type=Path, default=DEFAULT_CREDENTIAL_FILE)
    parser.add_argument("--auth-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--config-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--size")
    parser.add_argument("--quality")
    parser.add_argument("--output-format", choices=tuple(IMAGE_SUFFIXES), default="png")
    parser.add_argument("--n", type=int, default=1)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="Reuse existing valid outputs and generate only missing outputs")
    parser.add_argument("--status-file", type=Path,
                        help="Write a resumable JSON request status manifest")
    parser.add_argument("--request-id",
                        help="Stable status-manifest identifier for this request")
    parser.add_argument("--preflight", action="store_true",
                        help="Validate local inputs and credentials without contacting the provider")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _prompt(args: argparse.Namespace) -> str:
    if not args.prompt and not args.prompt_file:
        raise ValueError("--prompt or --prompt-file is required")
    value = args.prompt_file.read_text(encoding="utf-8-sig") if args.prompt_file else args.prompt
    value = value.strip()
    if not value:
        raise ValueError("Prompt cannot be empty")
    return value


def _validate(args: argparse.Namespace) -> tuple[str, list[Path]]:
    if args.command == "configure":
        return "", []
    if args.request_id and not args.status_file:
        raise ValueError("--request-id requires --status-file")
    if args.resume and args.force:
        raise ValueError("--resume and --force cannot be used together")
    prompt = _prompt(args)
    if not args.model.strip():
        raise ValueError("Model cannot be empty")
    if args.n < 1 or args.n > 10:
        raise ValueError("--n must be between 1 and 10")
    if args.command == "edit" and not args.image:
        raise ValueError("edit requires at least one --image")
    if args.command == "generate" and (args.image or args.mask):
        raise ValueError("--image and --mask are only valid with edit")
    for path in [*args.image, *([args.mask] if args.mask else [])]:
        if not path.is_file():
            raise ValueError(f"Input file not found: {path}")
    base_url = urlparse(args.base_url)
    if base_url.scheme != "https" or not base_url.netloc or base_url.query or base_url.fragment:
        raise ValueError("--base-url must be an HTTPS API URL")
    if args.out is None:
        raise ValueError("--out is required")
    if args.out.suffix.lower() != IMAGE_SUFFIXES[args.output_format]:
        raise ValueError(f"--out must end in {IMAGE_SUFFIXES[args.output_format]}")
    paths = [args.out] if args.n == 1 else [
        args.out.with_name(f"{args.out.stem}-{i}{args.out.suffix}")
        for i in range(1, args.n + 1)
    ]
    if not args.force and not args.resume:
        existing = [path for path in paths if path.exists()]
        if existing:
            raise ValueError(f"Output already exists: {existing[0]} (use --force to overwrite)")
    return prompt, paths


def _credential_file_key(path: Path) -> str:
    try:
        credentials = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Credential file is not valid JSON: {path}") from exc
    key = credentials.get("api_key") if isinstance(credentials, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"api_key is missing in credential file: {path}")
    return key.strip()


def _auth_file_key(path: Path) -> str:
    try:
        credentials = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Auth file is not valid JSON: {path}") from exc
    key = credentials.get("OPENAI_API_KEY") if isinstance(credentials, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"OPENAI_API_KEY is missing in {path}")
    return key.strip()


def _config_file_key(path: Path) -> str:
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Config file is not valid JSON: {path}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Config file must contain an object: {path}")

    providers = config.get("model_providers")
    if isinstance(providers, dict):
        custom = providers.get("custom")
        if isinstance(custom, dict):
            token = custom.get("experimental_bearer_token")
            if isinstance(token, str) and token.strip():
                return token.strip()
        for provider in providers.values():
            if isinstance(provider, dict):
                token = provider.get("experimental_bearer_token")
                if isinstance(token, str) and token.strip():
                    return token.strip()

    token = config.get("experimental_bearer_token")
    if isinstance(token, str) and token.strip():
        return token.strip()
    raise ValueError(f"experimental_bearer_token is missing in {path}")


def _save_credential(path: Path, key: str) -> None:
    key = key.strip()
    if not key:
        raise ValueError("API key cannot be empty")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump({"api_key": key}, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _configure(args: argparse.Namespace) -> None:
    key = getpass.getpass("Tardis API key (input hidden): ").strip()
    _save_credential(args.credential_file, key)
    print(f"Saved Tardis API key to {args.credential_file.resolve().as_posix()}")


def _api_key(
    credential_path: Path = DEFAULT_CREDENTIAL_FILE,
    auth_path: Path | None = None,
    config_path: Path | None = None,
) -> str:
    """Read the saved key, with legacy files available only by explicit request."""
    if auth_path is not None:
        if not auth_path.is_file():
            raise ValueError(f"Auth path is not a file: {auth_path}")
        return _auth_file_key(auth_path)
    if config_path is not None:
        return _config_file_key(config_path)
    if credential_path.exists():
        if not credential_path.is_file():
            raise ValueError(f"Credential path is not a file: {credential_path}")
        return _credential_file_key(credential_path)
    raise CredentialRequiredError(credential_path)


def _image_bytes(item: object) -> bytes:
    encoded = getattr(item, "b64_json", None)
    if encoded:
        return base64.b64decode(encoded, validate=True)
    url = getattr(item, "url", None)
    if url and urlparse(url).scheme == "https":
        with urlopen(url, timeout=120) as response:
            return response.read()
    raise ValueError("Provider returned neither base64 image data nor an HTTPS image URL")


def _detected_format(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json_atomic(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _write_image_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _status_key(args: argparse.Namespace, paths: list[Path]) -> str:
    return args.request_id or paths[0].resolve().as_posix()


def _update_status(
    args: argparse.Namespace,
    paths: list[Path],
    status: str,
    *,
    error: str | None = None,
    detail: str | None = None,
) -> None:
    if args.status_file is None:
        return
    if args.status_file.exists():
        try:
            manifest = json.loads(args.status_file.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Status file is not valid JSON: {args.status_file}") from exc
        if not isinstance(manifest, dict):
            raise ValueError(f"Status file must contain a JSON object: {args.status_file}")
    else:
        manifest = {}
    requests = manifest.setdefault("requests", {})
    if not isinstance(requests, dict):
        raise ValueError(f"Status file requests must be a JSON object: {args.status_file}")
    record = {
        "request_id": _status_key(args, paths),
        "command": args.command,
        "model": args.model,
        "output_paths": [path.resolve().as_posix() for path in paths],
        "status": status,
        "updated_at": _utc_now(),
    }
    if error is not None:
        record["error"] = error
    if detail is not None:
        record["detail"] = detail
    requests[record["request_id"]] = record
    manifest["version"] = 1
    manifest["updated_at"] = record["updated_at"]
    _write_json_atomic(args.status_file, manifest)


def _resume_paths(args: argparse.Namespace, paths: list[Path]) -> list[Path]:
    if not args.resume:
        return paths
    pending = []
    for path in paths:
        if not path.exists():
            pending.append(path)
            continue
        if _detected_format(path.read_bytes()) != args.output_format:
            raise ValueError(f"Existing output is not a valid {args.output_format} image: {path}")
        print(path.resolve().as_posix())
    return pending


def _safe_failure(exc: Exception) -> str:
    if isinstance(exc, ProviderRequestError):
        return str(exc)
    return f"phase=local; error={type(exc).__name__}"


def _request_images(args: argparse.Namespace, prompt: str, paths: list[Path]):
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install the openai Python package to make image requests") from exc

    options = {
        "model": args.model,
        "prompt": prompt,
        "n": len(paths),
        "output_format": args.output_format,
    }
    if args.size:
        options["size"] = args.size
    if args.quality:
        options["quality"] = args.quality

    api_key = _api_key(args.credential_file, args.auth_file, args.config_file)
    started = time.monotonic()
    try:
        with OpenAI(
            api_key=api_key,
            base_url=args.base_url,
            max_retries=0,
        ) as client:
            if args.command == "generate":
                return client.images.generate(**options)
            with ExitStack() as stack:
                images = [stack.enter_context(path.open("rb")) for path in args.image]
                options["image"] = images if len(images) > 1 else images[0]
                if args.mask:
                    options["mask"] = stack.enter_context(args.mask.open("rb"))
                return client.images.edit(**options)
    except Exception as exc:
        raise ProviderRequestError(
            "provider_request", args.base_url, exc, time.monotonic() - started,
        ) from exc


def run(args: argparse.Namespace) -> list[Path]:
    if args.command == "configure":
        _configure(args)
        return [args.credential_file]
    prompt, paths = _validate(args)
    if args.dry_run:
        if args.preflight:
            _api_key(args.credential_file, args.auth_file, args.config_file)
            print("Credentials configured")
        for path in paths:
            print(path.resolve().as_posix())
        return paths
    if args.preflight:
        _api_key(args.credential_file, args.auth_file, args.config_file)
        print("Credentials configured")
        return paths

    pending_paths = _resume_paths(args, paths)
    if not pending_paths:
        _update_status(args, paths, "succeeded", detail="all_outputs_already_present")
        return paths
    _update_status(args, paths, "running")
    try:
        result = _request_images(args, prompt, pending_paths)
        if len(result.data) != len(pending_paths):
            raise ValueError(
                f"Provider returned {len(result.data)} images; expected {len(pending_paths)}"
            )
        try:
            image_data = [_image_bytes(item) for item in result.data]
        except Exception as exc:
            raise ProviderRequestError(
                "image_download", args.base_url, exc, 0,
            ) from exc
        for data in image_data:
            if _detected_format(data) != args.output_format:
                raise ValueError("Provider returned an image with a different format than requested")
        for path, data in zip(pending_paths, image_data):
            _write_image_atomic(path, data)
            print(path.resolve().as_posix())
    except Exception as exc:
        _update_status(
            args,
            paths,
            "unknown" if isinstance(exc, ProviderRequestError) and exc.uncertain else "failed",
            error=_safe_failure(exc),
        )
        raise
    _update_status(args, paths, "succeeded")
    return paths


def main() -> int:
    args = _parser().parse_args()
    try:
        run(args)
    except Exception as exc:
        if isinstance(exc, ProviderRequestError):
            print(f"Provider request failed: {exc}", file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())