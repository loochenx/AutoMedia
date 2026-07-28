from typing import Any


def to_camel(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            camel = key.split("_")[0] + "".join(part.capitalize() for part in key.split("_")[1:])
            if camel == "posterUrl":
                camel = "posterURL"
            result[camel] = to_camel(item)
        return result
    if isinstance(value, list):
        return [to_camel(item) for item in value]
    return value
