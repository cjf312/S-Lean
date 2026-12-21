import json


def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except:  # noqa: E722  planted bug 4b: every error is swallowed silently
        pass
    return {}
