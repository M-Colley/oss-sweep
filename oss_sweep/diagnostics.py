"""Read-only setup checks. Never performs inference, pulls models, or writes state."""

from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .config import load_config
from .providers import ProviderError, validate_config


_MAX_INT = 2**63 - 1
_MAX_MODEL_METADATA = 1024 * 1024


class _MetadataError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise _MetadataError("Ollama redirected the metadata request; check its configured loopback endpoint.")


def _check(name, status, message, next_step=None):
    result = {"name": name, "status": status, "message": message}
    if next_step:
        result["next_step"] = next_step
    return result


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("Invalid amount")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid amount") from None
    if not result.is_finite() or result < 0 or result > _MAX_INT:
        raise ValueError("Invalid amount")
    return result


def _budget_check(config):
    budget = config["budget"]
    try:
        for key in ("weekly_tokens", "weekly_jobs"):
            value = budget.get(key)
            if type(value) is not int or not 0 <= value <= _MAX_INT:
                raise ValueError("Invalid cap")
        usd = _decimal(budget.get("weekly_usd"))
        if usd > Decimal(_MAX_INT) / 1000000:
            raise ValueError("USD cap is too large")
    except ValueError:
        return _check("weekly_budget", "error", "Weekly budget settings contain an invalid or excessive amount.",
                      "Run configure with --weekly-tokens, --weekly-usd and --weekly-jobs to set valid nonnegative allowances."), False
    if budget["weekly_tokens"] == 0 or budget["weekly_jobs"] == 0:
        return _check("weekly_budget", "warning", "A zero token or job allowance will prevent inference.",
                      "When ready to run, use: python -m oss_sweep configure --weekly-tokens COUNT --weekly-jobs COUNT"), False
    if config["provider"].get("kind") == "openai" and usd < Decimal("0.000001"):
        return _check("weekly_budget", "warning", "The weekly USD allowance will prevent paid inference.",
                      "Set a positive paid allowance with: python -m oss_sweep configure --weekly-usd AMOUNT"), False
    return _check("weekly_budget", "ok", "Weekly budget settings are valid; no ledger was opened or changed."), True


def _state_check(state_dir):
    try:
        directory = Path(state_dir).expanduser().resolve()
        ancestor = directory
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise ValueError("A parent is a file")
        if not os.access(ancestor, os.W_OK):
            raise PermissionError("Directory is not writable")
    except (OSError, ValueError, RuntimeError):
        return _check("state_directory", "error", "The worker state directory does not appear writable.",
                      "Choose a writable --state-dir directory whose parent is a folder."), False
    return _check("state_directory", "ok", "The state directory's existing parent appears writable; no files were created."), True


def _ollama_models(provider):
    """Read the local model inventory once, without inference or credentials."""
    base = provider.get("base_url", "http://127.0.0.1:11434").rstrip("/")
    request = Request(base + "/api/tags", headers={"Accept": "application/json"}, method="GET")
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=3) as response:
            if response.status != 200:
                raise _MetadataError("Ollama returned an unexpected status for its model inventory.")
            raw = response.read(_MAX_MODEL_METADATA + 1)
        if len(raw) > _MAX_MODEL_METADATA:
            raise _MetadataError("Ollama's model inventory exceeded the 1 MiB metadata limit.")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("Invalid inventory")
        models = set()
        for entry in payload["models"]:
            if not isinstance(entry, dict):
                raise ValueError("Invalid model entry")
            names = [entry.get(key) for key in ("name", "model") if isinstance(entry.get(key), str) and entry[key]]
            if not names:
                raise ValueError("Missing model name")
            models.update(names)
        return models
    except _MetadataError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException):
        raise _MetadataError("Could not read Ollama's local model inventory.") from None
    except (ValueError, UnicodeError, RecursionError):
        raise _MetadataError("Ollama returned an invalid model inventory.") from None


def diagnose(config_path: Path, state_dir: Path, *, check_ollama: bool = True) -> dict:
    """Return actionable setup checks without spending model tokens.

    ``ready_for_inference`` means ready to attempt a request, not guaranteed
    model access. OpenAI entitlement is never queried. With ``check_ollama=False``
    only its local configuration is checked and readiness remains unverified.
    """
    checks = []
    result = {"status": "setup_needed", "checks": checks, "ready_for_inference": False}
    try:
        path = Path(config_path).expanduser()
        if not path.exists():
            checks.append(_check("configuration", "error", "No worker configuration was found.", "Run: python -m oss_sweep init"))
            return result
        config = load_config(path)
    except (OSError, ValueError, RuntimeError, RecursionError):
        checks.append(_check("configuration", "error", "The configuration could not be read or contains invalid settings.",
                             "Open the configuration file and check its TOML syntax, required tables, and [limits] values."))
        return result
    checks.append(_check("configuration", "ok", "Configuration and source limits are valid."))
    budget, budget_ready = _budget_check(config)
    checks.append(budget)
    state, state_ready = _state_check(state_dir)
    checks.append(state)
    provider = config["provider"]
    kind = provider.get("kind")
    if isinstance(kind, str):
        result["provider"] = kind if kind in ("manual", "ollama", "openai") else "unknown"
    if kind == "manual":
        checks.append(_check("provider", "warning", "Manual mode is ready for prompt export and result import; automatic inference is not configured.",
                             "Use export-task and import-result, or select local inference with: python -m oss_sweep configure --provider ollama --model NAME"))
        return result
    try:
        validate_config(provider)
    except ProviderError as error:
        # ProviderError messages are deliberately sanitized by the adapter.
        checks.append(_check("provider", "error", str(error),
                             "Use configure --provider PROVIDER --model NAME to select a model. Check base_url in the file; for API mode, set the environment variable named by api_key_env to your API key."))
        return result
    checks.append(_check("provider", "ok", "Provider endpoint and model settings are valid."))
    provider_ready = True
    if kind == "ollama":
        if not check_ollama:
            checks.append(_check("ollama_model", "warning", "Local model inventory check was skipped; service and model availability are unverified.",
                                 "Run doctor with the local inventory check enabled before starting inference."))
        else:
            try:
                available = _ollama_models(provider)
            except _MetadataError as error:
                checks.append(_check("ollama_service", "error", str(error),
                                     "Install or start Ollama, then check the configured loopback base_url and run doctor again."))
                provider_ready = False
            else:
                checks.append(_check("ollama_service", "ok", "Ollama's local model inventory is reachable; no inference was requested."))
                model = provider["model"]
                aliases = {model}
                if ":" not in model.rsplit("/", 1)[-1]:
                    aliases.add(model + ":latest")
                if not aliases.intersection(available):
                    checks.append(_check("ollama_model", "error", "The configured model is not installed in this Ollama service.",
                                         f"Install it yourself with: ollama pull {model}, or select an installed model with: python -m oss_sweep configure --model NAME. Then run doctor again."))
                    provider_ready = False
                else:
                    checks.append(_check("ollama_model", "ok", "The configured local model is installed; no inference was requested."))
    elif kind == "openai":
        checks.append(_check("api_credentials", "ok", "API credentials are configured; no request was sent to OpenAI."))
        try:
            inputs = _decimal(config["rates"].get("input_per_million"))
            outputs = _decimal(config["rates"].get("output_per_million"))
            if inputs <= 0 or outputs <= 0:
                raise ValueError("Positive rates required")
        except ValueError:
            checks.append(_check("api_prices", "error", "Paid API mode needs positive finite input and output token prices.",
                                 "Use: python -m oss_sweep configure --input-rate PRICE --output-rate PRICE, using the model's current USD prices per million tokens."))
            provider_ready = False
        else:
            checks.append(_check("api_prices", "ok", "Paid token prices are configured; their accuracy is the operator's responsibility."))
        checks.append(_check("api_access", "warning", "Account balance, model access and current pricing have not been verified.",
                             "Confirm those details in your provider account before starting a paid review."))
    ready = budget_ready and state_ready and provider_ready
    result["ready_for_inference"] = ready
    result["status"] = "ready" if ready else "setup_needed"
    return result
