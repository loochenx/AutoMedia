"""Read-only presentation binding, independent of legacy completion gates."""

from pathlib import Path
from typing import Any

from app.services.drivemby import DrivembyError
from app.services.drivemby_observer import NasBinding


def prepare_observation_config(value: Any, local_root: str) -> dict | None:
    if value is None:
        return None
    keys = {'enabled', 'sourceId', 'localRoot', 'fileBaseURL', 'redirectFrom', 'redirectTo', 'fileProbeURL', 'entryMode'}
    if not isinstance(value, dict) or set(value) - keys or type(value.get('enabled')) is not bool:
        raise ValueError('Drivemby 独立观察配置无效')
    if not value['enabled']:
        return dict(value)
    try:
        binding = binding_for(value)
        if str(binding.local_root) != local_root or not Path(local_root).is_absolute():
            raise ValueError
    except (DrivembyError, KeyError, TypeError, ValueError):
        raise ValueError('Drivemby 独立观察映射无效') from None
    return dict(value)


def binding_for(config: dict) -> NasBinding:
    return NasBinding(config["sourceId"], Path(config["localRoot"]), config["fileBaseURL"],
                      config["redirectFrom"], config["redirectTo"], config.get("fileProbeURL"),
                      config.get("entryMode", "gateway"))
