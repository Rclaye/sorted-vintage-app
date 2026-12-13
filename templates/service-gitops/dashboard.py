"""Writes template/overlays/dev/red-dashboard.json.jinja, a new service's RED dashboard (T092).

The panels come from the gitops repo's platform/observability/dashboards/red.py, the generator of
the other services' RED dashboards, so every service's dashboard looks the same. Run it after
changing red.py, from this folder, with the gitops checkout beside this repo or its path given:

    python3 dashboard.py [path/to/sorted-vintage-gitops]

The output is JSON wrapped in Jinja raw blocks: Grafana's own {{route}} placeholders stay as they
are, and only the service's name and description are filled in by Copier.
"""

import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME, ABOUT = "SV_TEMPLATE_SERVICE", "SV_TEMPLATE_DESCRIPTION."


def load_red(gitops: Path):
    spec = importlib.util.spec_from_file_location(
        "red", gitops / "platform/observability/dashboards/red.py"
    )
    red = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(red)
    return red


def main() -> None:
    gitops = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else HERE.parents[2] / "sorted-vintage-gitops"
    )
    # No newline inside the raw block: Copier keeps the template's own final newline
    # (keep_trailing_newline), so one there too rendered two, which end-of-file-fixer rejects.
    text = json.dumps(load_red(gitops).http_dashboard(NAME, NAME, ABOUT), indent=2)
    if "{% endraw %}" in text:
        raise SystemExit(
            "the dashboard JSON contains {% endraw %}; it cannot be wrapped"
        )
    text = text.replace(NAME, "{% endraw %}{{ service_name }}{% raw %}")
    text = text.replace(
        ABOUT, "{% endraw %}{{ (service_description | tojson)[1:-1] }}.{% raw %}"
    )
    out = HERE / "template/overlays/dev/red-dashboard.json.jinja"
    out.write_text("{% raw %}" + text + "{% endraw %}\n")
    print(out.relative_to(HERE))


if __name__ == "__main__":
    main()
