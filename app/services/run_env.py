"""
Sichtbarkeit der Environment-Variablen eines Runs.

``PipelineRun.env_vars`` enthält default_env, manuelle Werte und entschlüsselte
Secrets in einem flachen Dict. Welche Keys Secrets sind, hält der Executor beim
Anlegen des Runs in ``PipelineRun.secret_env_keys`` fest; hier wird daraus, was die
API herausgibt.
"""

import re
from typing import Dict, List, Optional

from app.models import PipelineRun

MASK = "***"

_INTERNAL_PREFIX = "_fastflow_"

# Rückfallebene für Werte, deren Herkunft nichts über sie sagt: Manuell gestartete
# Runs und Webhooks können Zugangsdaten als normale env_vars übergeben. Im Zweifel
# maskieren — ein unnötiges *** ist harmloser als ein sichtbares Passwort.
_SECRET_NAME_PATTERN = re.compile(
    r"SECRET|PASSWORD|PASSWD|PASSPHRASE|TOKEN|CREDENTIAL|APIKEY"
    r"|(?:^|[_.-])(?:KEY|PWD|PAT)(?=$|[_.-])",
    re.IGNORECASE,
)
# Zugangsdaten in einer URL, z. B. postgresql://user:pass@host/db
_URL_CREDENTIALS_PATTERN = re.compile(r"://\S*@")


def secret_env_keys(run: PipelineRun) -> List[str]:
    """
    Keys, die als Secret gelten.

    Runs aus der Zeit vor der Spalte haben None: Ihre Herkunft ist nicht mehr
    rekonstruierbar, deshalb gilt dort jeder Key als Secret. Retries geben das
    Ergebnis an ``run_pipeline`` weiter, weil sie die entschlüsselten Werte des
    Vorgängers als gewöhnliche env_vars übergeben.
    """
    if run.secret_env_keys is not None:
        return list(run.secret_env_keys)
    return [key for key in (run.env_vars or {}) if not key.startswith(_INTERNAL_PREFIX)]


def masked_env_vars(run: PipelineRun) -> Optional[Dict[str, str]]:
    """env_vars des Runs für die API, Secrets durch ``***`` ersetzt."""
    if not run.env_vars:
        return run.env_vars
    secrets = set(secret_env_keys(run))
    return {
        key: MASK if _is_secret(key, value, secrets) else value
        for key, value in run.env_vars.items()
    }


def _is_secret(key: str, value: str, secrets: set) -> bool:
    if key in secrets:
        return True
    if key.startswith(_INTERNAL_PREFIX):
        return False
    return bool(
        _SECRET_NAME_PATTERN.search(key) or _URL_CREDENTIALS_PATTERN.search(str(value))
    )
